"""Automatic Tableau adapter: discover identifiers, probe metadata, discard cells."""

import asyncio
import time
import uuid
from urllib.parse import urlsplit

from .access_paths import make_path
from .access_tableau_bridge import ACCESS
from .access_tableau_dialogs import TableauDialogMixin
from .access_tableau_enrichment import ENRICHMENT
from .access_tableau_probe import FieldProbeMixin
from .discovery import Discovery
from .tableau_browser import TableauApiError, TableauBrowser
from .urls import origin


class AccessTableauBrowser(FieldProbeMixin, TableauDialogMixin, TableauBrowser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.phases = []

    def setup_args(self):
        return super().setup_args() | {
            "parameters": self.policy.tableau_parameters
            if self.policy.tableau_parameter_strategy == "initial"
            else {}
        }

    async def wait_ready(self):
        started = time.monotonic()
        outcome = "cancelled"
        try:
            await super().wait_ready()
            outcome = "ok"
        except Exception as exc:
            outcome = "ready_timeout" if type(exc).__name__ == "TimeoutError" else type(exc).__name__
            if outcome == "ready_timeout":
                raise TableauApiError("tableau_ready_timeout", limit=True) from None
            raise
        finally:
            self.phases.append(
                {
                    "command": "initial_load",
                    "seconds": round(time.monotonic() - started, 3),
                    "outcome": outcome,
                }
            )

    def evidence(self):
        return super().evidence() | {
            "parameter_strategy": self.policy.tableau_parameter_strategy,
            "phases": self.phases,
        }

    def permits_post(self, url):
        return super().permits_post(url) or (
            self.policy.probe_vds
            and origin(url) == origin(self.policy.url)
            and urlsplit(url).path == "/api/v1/vizql-data-service/read-metadata"
        )

    async def metadata(self, command, **args):
        if self.stop_reason:
            raise TableauApiError(self.stop_reason, limit=True)
        self.reader_calls += 1
        started = time.monotonic()
        outcome = "cancelled"
        field_probe = command in {"access_dynamic_domain", "access_selected_marks"}
        if field_probe:
            self.active_field_probe = uuid.uuid4().hex
            args["probeToken"] = self.active_field_probe
        seconds = (
            self.policy.tableau_load_timeout
            if command
            in {
                "access_prepare",
                "access_parameters",
                "access_sheet",
                "access_isolate",
                "access_restore_identity",
                "access_dynamic_domain",
            }
            else self.timeout
        )
        try:
            async with asyncio.timeout(seconds):
                result = await self.page.evaluate(
                    ENRICHMENT
                    if command
                    in {
                        "access_isolate",
                        "access_scoped_domain",
                        "access_restore_identity",
                        "access_dynamic_domain",
                        "access_selected_marks",
                    }
                    else ACCESS,
                    {"command": command, "args": args, "cap": self.policy.max_response_bytes},
                )
            if "error" in result:
                outcome = result["error"]["code"]
                raise TableauApiError(**result["error"])
            outcome = "ok"
            return result["result"]
        except TimeoutError:
            # A timed-out JS reader may still run. Close this context instead of stacking probes.
            self.stop_reason = "metadata_timeout"
            outcome = "metadata_timeout"
            raise TableauApiError("metadata_timeout", limit=True) from None
        finally:
            if field_probe:
                self.active_field_probe = ""
            if len(self.phases) < 2000:
                self.phases.append(
                    {"command": command, "seconds": round(time.monotonic() - started, 3), "outcome": outcome}
                )


def _domain_field(sources: dict | None, name: str, recipe: dict) -> dict:
    """Bind a recipe only when one data source uniquely identifies the field."""
    matches = [
        (ds["id"], field)
        for ds in (sources or {}).get("items", [])
        for field in ds["fields"]["items"]
        if field["name"] == name
    ]
    if len(matches) != 1:
        return {"id": name, "name": name, "type": "unknown"}
    recipe["source"], field = matches[0]
    return field


async def _inventory_worksheets(request, call, add):
    """Read the workbook in order, leaving field probes until after the metadata pass."""
    domain_jobs = []

    async def read(selected, mode, **options):
        data, recipe = await call("access_reader", selected, mode=mode, **options)
        if data is not None:
            add(
                recipe,
                data["fields"]["items"],
                "observed",
                scope=mode,
                row_count=data["rowCount"],
                row_count_limited=data["rowCountLimited"],
                probe_rows=data["sampleRows"],
                parameter_state_confirmed=data["parameter_state_confirmed"],
            )

    async def inventory(selected, mode):
        tables, recipe = await call("access_tables", selected)
        if tables is None:
            return
        add(recipe, tables=tables, scope=f"{mode}_table_inventory")
        if request.probe_readers:
            for table in tables["items"]:
                await read(selected, mode, table=table["id"])

    workbook, _ = await call("access_workbook", {})
    prepared, _ = await call("access_prepare", {})
    if not prepared:
        raise TableauApiError("update_state_unconfirmed", limit=True)
    if request.tableau_parameters:
        applied, _ = await call("access_parameters", {}, parameters=request.tableau_parameters)
        if not applied or not applied.get("applied"):
            raise TableauApiError("parameter_selection_unconfirmed", limit=True)
    for sheet in (workbook or {}).get("sheets", {}).get("items", []):
        selected = {"sheet": sheet["name"], "parameters": request.tableau_parameters}
        children, _ = await call("access_sheet", selected)
        for ws in (children or {}).get("items", []):
            selected = {
                "sheet": sheet["name"],
                "worksheet": ws["name"],
                "parameters": request.tableau_parameters,
            }
            columns, recipe = await call("access_columns", selected)
            if columns is not None:
                add(recipe, columns["fields"]["items"], scope="worksheet_summary")
            sources, recipe = await call("access_sources", selected)
            for ds in (sources or {}).get("items", []):
                add(
                    {**recipe, "source": ds["id"]},
                    ds["fields"]["items"],
                    source_name=ds["name"],
                    schema_available=ds["schemaAvailable"],
                    scope="datasource_schema",
                )
            controls, recipe = await call("access_controls", selected)
            if controls is not None:
                add(recipe, controls=controls, scope="filter_and_parameter_metadata")
                domain_jobs.append((selected, columns, sources, controls))
            if request.probe_readers:
                await read(selected, "summary")
            await inventory(selected, "underlying")
            for ds in (sources or {}).get("items", []):
                source_selector = {**selected, "source": ds["id"]}
                await inventory(source_selector, "logical")
                if request.probe_vds:
                    data, recipe = await call("access_vds", source_selector)
                    if data is not None:
                        fields = data.pop("fields")["items"]
                        add(
                            recipe,
                            fields,
                            outcome="advertised"
                            if data["accessible"]
                            else "permission_required"
                            if data["permission"]
                            else "unresolved",
                            scope="vds_metadata_capability",
                            query_access_verified=False,
                            **data,
                        )
    return domain_jobs


async def tableau_pass(request, seconds, requests, byte_budget):
    policy = request.model_copy(update={"max_requests": requests, "max_total_bytes": byte_budget})
    discovery = Discovery(policy)
    browser = AccessTableauBrowser(discovery, timeout=min(request.timeout, seconds), mode=request.browser)
    paths, deferred = [], []
    bounds = {
        "maxSheets": request.max_sheets,
        "maxWorksheets": request.max_worksheets,
        "maxSources": request.max_sources,
        "maxTables": request.max_tables,
        "maxFields": request.max_fields,
        "maxIdentitySamples": request.max_identity_samples,
    }

    def limits(value):
        if isinstance(value, dict):
            if value.get("truncated"):
                deferred.append("tableau_metadata_item_limit")
            for child in value.values():
                limits(child)
        elif isinstance(value, list):
            for child in value:
                limits(child)

    async def call(command, selector, **args):
        recipe = {**selector, "command": command, "arguments": args}
        try:
            result = await browser.metadata(command, **bounds, **selector, **args)
            limits(result)
            return result, recipe
        except TableauApiError as exc:
            paths.append(
                make_path(
                    request.url,
                    "tableau",
                    "SDK",
                    recipe,
                    outcome="permission_required" if exc.permission else "unresolved",
                    code=exc.code,
                )
            )
            if exc.limit:
                raise
            return None, recipe

    def add(recipe, fields=(), outcome="advertised", **details):
        path = make_path(
            request.url,
            "tableau",
            "SDK",
            recipe,
            fields,
            outcome=outcome,
            replay="open publisher SDK in a new context; rediscover names/IDs; run command",
            **details,
        )
        paths.append(path)

    try:
        async with asyncio.timeout(seconds):
            async with browser:
                domain_jobs = await _inventory_worksheets(request, call, add)
                # Open actual viewer/format dialogs before probing field lookups.
                if request.discover_dialogs:
                    seen_sheets = set()
                    for selected, _, _, _ in domain_jobs:
                        if selected["sheet"] in seen_sheets:
                            continue
                        seen_sheets.add(selected["sheet"])
                        await call("access_sheet", {"sheet": selected["sheet"]})
                        paths.extend(await browser.inspect_dialogs(selected))
                    deferred.extend(browser.dialog_limits)
                # Potentially expensive domains run after every worksheet reader/schema probe.
                for job_index, (selected, columns, sources, controls) in enumerate(domain_jobs):
                    if request.probe_enrichment and request.probe_readers:
                        isolated, isolation_recipe = await call("access_isolate", selected)
                        if isolated and isolated.get("isolated"):
                            add(
                                isolation_recipe,
                                isolated["summaryFields"],
                                "observed",
                                scope="isolated_summary_row",
                                identity_field=isolated["identityField"],
                                summary_rows=1,
                                parameter_state_confirmed=isolated["parameter_state_confirmed"],
                                sampled_records_exported=False,
                            )
                            targets = [
                                f
                                for f in controls["filters"]["items"]
                                if f["domainAvailable"] and f["name"] != isolated["identityField"]
                            ]
                            try:
                                for f in targets[: request.max_enrichment_fields]:
                                    data, recipe = await call(
                                        "access_scoped_domain", selected, field=f["name"]
                                    )
                                    if data is None:
                                        continue
                                    field = _domain_field(sources, f["name"], recipe)
                                    recipe["identity_field"] = isolated["identityField"]
                                    add(
                                        recipe,
                                        [field],
                                        "observed"
                                        if data["isolated"] and data["singleton"]
                                        else "unresolved",
                                        scope=data["scope"],
                                        domain_size=data["domain_size"],
                                        parameter_state_confirmed=data["parameter_state_confirmed"],
                                        single_summary_row=data["isolated"],
                                        singleton=data["singleton"],
                                        entity_values_exported=False,
                                        replay_steps=[
                                            "sample bounded summary rows",
                                            "apply dynamically chosen identity filter",
                                            "require exactly one unlimited summary row",
                                            "get relevant domain for this field",
                                            "require one domain value",
                                            "restore original filter",
                                        ],
                                    )
                                if len(targets) > request.max_enrichment_fields:
                                    deferred.append("enrichment_field_limit")
                                if request.probe_schema_fields:
                                    from .access_field_candidates import field_candidates

                                    candidates = field_candidates(paths, sources, selected)
                                    for source_id, field in candidates[: request.max_schema_field_probes]:
                                        data, recipe = await call(
                                            "access_dynamic_domain",
                                            {**selected, "source": source_id},
                                            field=field["name"],
                                            field_id=field["id"],
                                        )
                                        if data is not None:
                                            available = data.pop("available") and data.get("singleton", False)
                                            add(
                                                recipe,
                                                [field],
                                                "observed"
                                                if available
                                                else "permission_required"
                                                if data.get("permission")
                                                else "unresolved",
                                                **data,
                                            )
                                    if len(candidates) > request.max_schema_field_probes:
                                        deferred.append("schema_field_probe_limit")
                                if request.probe_selected_marks:
                                    data, recipe = await call("access_selected_marks", selected)
                                    if data is not None:
                                        fields = data.pop("fields", [])
                                        available = data.pop("available")
                                        add(
                                            recipe,
                                            fields,
                                            "observed"
                                            if available
                                            else "permission_required"
                                            if data.get("permission")
                                            else "unresolved",
                                            **data,
                                        )
                            finally:
                                if job_index + 1 < len(domain_jobs):
                                    await call("access_restore_identity", selected)
                                else:
                                    # No later reads share this isolated context. Its closure
                                    # discards the selection without recomputing the full view.
                                    browser.phases.append(
                                        {
                                            "command": "access_restore_identity",
                                            "seconds": 0,
                                            "outcome": "skipped_final_context_disposal",
                                        }
                                    )
                            continue
                    candidates = [f for f in controls["filters"]["items"] if f["domainAvailable"]]
                    # Prefer controls not already represented in summary columns.
                    names = {f["name"] for f in (columns or {}).get("fields", {}).get("items", [])}
                    candidates.sort(key=lambda f: f["name"] in names)
                    for f in candidates[: request.max_domain_probes]:
                        data, recipe = await call("access_domain", selected, field=f["name"])
                        if data is not None:
                            field = _domain_field(sources, f["name"], recipe)
                            add(
                                recipe,
                                [field],
                                "observed",
                                scope=data["scope"],
                                domain_size=data["count"],
                                parameter_state_confirmed=data["parameter_state_confirmed"],
                                entity_rows_available=False,
                            )
                    if len(candidates) > request.max_domain_probes:
                        deferred.append("filter_domain_probe_limit")
    except TimeoutError:
        deferred.append("tableau_time_budget")
    except TableauApiError as exc:
        deferred.append("tableau:" + exc.code)
    except Exception as exc:
        deferred.append("tableau_failure:" + type(exc).__name__)
    finally:
        await discovery.transport.close()
    return {
        "paths": paths,
        "targets": [],
        "deferred": deferred,
        "engine": browser.runtime.selected if browser.runtime else "",
        "evidence": browser.evidence(),
        "requests": discovery.transport.requests,
        "bytes": discovery.transport.bytes,
    }
