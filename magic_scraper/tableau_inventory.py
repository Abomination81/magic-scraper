"""Resumable, independently checked Tableau interface inventories."""

import asyncio
import json
import time
from fnmatch import fnmatchcase

from filelock import FileLock

from .acquisition_store import AcquisitionStore, AcquisitionLimit
from .artifacts import atomic_write
from .batch import no_symlink
from .credentials import fingerprint
from .file_batch import export_jsonl
from .harvest import Collector
from .recipes import CollectionRecipe
from .tableau_access import configure_tableau_access
from .tableau_browser import TableauBrowser, TableauApiError
from .tableau_inventory_spec import TableauInventoryRequest
from .tableau_spec import TableauQuery, is_view
from .urls import clean, safe_url


def selected(name, patterns):
    return any(fnmatchcase(name, pattern) for pattern in patterns)


def problems(value, path=""):
    if isinstance(value, dict):
        if value.get("truncated") is True:
            yield {"path": path, "reason": "metadata_limit"}
        if isinstance(value.get("error"), dict):
            yield {"path": path, "reason": "metadata_unavailable", **value["error"]}
        for key, child in value.items():
            yield from problems(child, path + "/" + key)
    elif isinstance(value, list):
        for i, child in enumerate(value):
            yield from problems(child, path + "/" + str(i))


def compatible(old, new, prefix=False):
    """Raising an inventory limit may extend an observed prefix, not change it."""
    if isinstance(old, dict) and isinstance(new, dict):
        if "error" in old:
            return True
        if set(old) != set(new):
            return False
        return all(
            (key == "truncated" and old[key] is True)
            or compatible(value, new[key], old.get("truncated") is True)
            for key, value in old.items()
        )
    if isinstance(old, list) and isinstance(new, list):
        return (len(new) >= len(old) if prefix else len(new) == len(old)) and all(
            compatible(a, b) for a, b in zip(old, new)
        )
    return type(old) is type(new) and old == new


def named_items(items, *, key="name"):
    if (
        not isinstance(items, list)
        or any(
            not isinstance(x, dict) or not isinstance(x.get(key), str) or not 1 <= len(x[key]) <= 2000
            for x in items
        )
        or len({x[key] for x in items}) != len(items)
    ):
        raise ValueError("tableau_inventory_invalid_or_duplicate_identifiers")
    return items


def queries(metadata, modes):
    base = {"sheet": metadata["sheet"], "worksheet": metadata["name"]}
    if "summary" in modes:
        yield TableauQuery(**base)
    if "underlying" in modes:
        for table in named_items(metadata.get("tables", {}).get("value", {}).get("items", []), key="id"):
            yield TableauQuery(**base, mode="underlying", logical_table_id=table["id"])
    if "datasource" in modes:
        for source in named_items(
            metadata.get("datasources", {}).get("value", {}).get("items", []), key="id"
        ):
            for table in named_items(source.get("tables", {}).get("value", {}).get("items", []), key="id"):
                yield TableauQuery(
                    **base, mode="datasource", datasource_id=source["id"], logical_table_id=table["id"]
                )


class TableauInventory(Collector):
    def __init__(self, request, directory, *, client=None):
        if request.recipe.method != "GET" or not is_view(request.recipe.url):
            raise ValueError("Tableau inventory requires a published GET view")
        super().__init__(request, directory, client=client)
        self.limits = request.inventory
        self.reason, self.browser, self.replayed = "", None, 0
        self.status = "partial"
        self.contract = None
        self.notes = []
        self.expected_sheets = self.expected_worksheets = 0

    def configure_access(self):
        configure_tableau_access(self.transport, self.request.recipe.url, self.request.recipe.access_binding)

    def key(self, kind, sheet, worksheet=""):
        return kind + ":" + fingerprint([sheet, worksheet])

    def add_unit(self, kind, sheet, worksheet="", parent=""):
        key = self.key(kind, sheet, worksheet)
        if self.store.read("job", key) is None:
            self.store.put("input", "verification", {"hash": None})
            self.store.put(
                "job",
                key,
                {
                    "id": key,
                    "kind": kind,
                    "sheet": sheet,
                    "worksheet": worksheet,
                    "parent": parent,
                    "status": "pending",
                    "metadata": None,
                    "metadata_hash": None,
                    "failures": 0,
                    "issues": [],
                    "bounds": [],
                },
            )

    def bounds(self):
        return [self.limits.max_datasources, self.limits.max_tables, self.limits.max_domain_values]

    def expand(self):
        root = self.store.read("input", "workbook")
        if not root:
            return
        chosen = [
            x for x in named_items(root["metadata"]["published"]) if selected(x["name"], self.limits.sheets)
        ]
        self.expected_sheets = len(chosen)
        for sheet in chosen[: self.limits.max_sheets]:
            self.add_unit("sheet", sheet["name"])
        self.expected_worksheets = 0
        created = self.store.db.execute(
            "SELECT count(*) FROM entries WHERE kind='job' AND key LIKE 'worksheet:%'"
        ).fetchone()[0]
        for unit in self.store.rows("job"):
            if unit["kind"] != "sheet" or not unit["metadata"]:
                continue
            for ws in named_items(unit["metadata"]["worksheets"]):
                if not selected(ws["name"], self.limits.worksheets):
                    continue
                self.expected_worksheets += 1
                key = self.key("worksheet", unit["sheet"], ws["name"])
                if self.store.read("job", key) is None and created < self.limits.max_worksheets:
                    self.add_unit("worksheet", unit["sheet"], ws["name"], unit["id"])
                    created += 1

    async def call(self, command, **args):
        result = await self.browser.call(command, **args)
        if self.browser.access_failure:
            raise TableauApiError(self.browser.access_failure, permission=True)
        return result

    async def workbook(self):
        value = await self.call("inventory_workbook")
        named_items(value.get("published"))
        if not isinstance(value.get("name"), str) or any(
            x.get("type") not in {"worksheet", "dashboard", "story"} or type(x.get("index")) is not int
            for x in value["published"]
        ):
            raise ValueError("tableau_inventory_invalid_workbook")
        saved = self.store.read("input", "workbook")
        if saved and saved["metadata"] != value:
            raise ValueError("tableau_inventory_published_sheets_changed")
        with self.store.transaction():
            if not saved:
                self.store.put("input", "workbook", {"metadata": value, "hash": fingerprint(value)})
            self.expand()

    async def unit(self, item, verify):
        if item["kind"] == "sheet":
            data = await self.call("inventory_sheet", sheet=item["sheet"])
            named_items(data.get("worksheets"))
            if data.get("name") != item["sheet"]:
                raise ValueError("tableau_inventory_sheet_changed")
            if data.get("type") == "story":
                data["error"] = {"code": "story_reader_inventory_unsupported"}
        else:
            data = await self.call(
                "inventory_worksheet",
                sheet=item["sheet"],
                worksheet=item["worksheet"],
                modes=self.limits.modes,
                domains=self.limits.include_domains,
                maxValues=self.limits.max_domain_values,
                maxTables=self.limits.max_tables,
                maxSources=self.limits.max_datasources,
            )
            if data.get("name") != item["worksheet"] or data.get("sheet") != item["sheet"]:
                raise ValueError("tableau_inventory_worksheet_changed")
            # Validate every executable identifier before committing the unit.
            for _ in queries(data, self.limits.modes):
                pass
        if verify and data != item["metadata"]:
            raise ValueError("tableau_inventory_metadata_changed")
        if not verify and item.get("previous") and not compatible(item["previous"], data):
            raise ValueError("tableau_inventory_metadata_prefix_changed")
        item.pop("previous", None)
        item.update(
            metadata=data,
            metadata_hash=fingerprint(data),
            issues=list(problems(data)),
            status="verified" if verify else "captured",
            bounds=self.bounds(),
            failures=0,
        )
        with self.store.transaction():
            self.store.put("job", item["id"], item)
            if item["kind"] == "sheet":
                self.expand()
        self.pages_this_run += 1
        self.replayed += int(verify)

    async def collect(self):
        while self.pages_this_run < self.request.max_pages:
            if self.transport.native:
                # The previous context is closed. Carry counts, never its session authority.
                self.transport.native.sessions.clear()
            self.browser = TableauBrowser(
                self.robots, timeout=self.request.timeout, mode=self.request.browser
            )
            try:
                async with self.browser:
                    await self.workbook()
                    verify = next(self.store.rows("job", "pending"), None) is None
                    status = "captured" if verify else "pending"
                    while self.pages_this_run < self.request.max_pages:
                        item = next(self.store.rows("job", status), None)
                        if item is None:
                            break
                        try:
                            await self.unit(item, verify)
                        except TableauApiError as exc:
                            item["failures"] += 1
                            if (
                                exc.permission
                                and item["failures"] >= 2
                                and self.browser.access_failure != "authentication_required"
                            ):
                                item.update(
                                    status="blocked",
                                    issues=[
                                        {"reason": "reader_metadata_permission_unavailable", "code": exc.code}
                                    ],
                                )
                            with self.store.transaction():
                                self.store.put("job", item["id"], item)
                            raise
                    if verify:
                        await self.workbook()
                        if not any(next(self.store.rows("job", s), None) for s in ("pending", "captured")):
                            with self.store.transaction():
                                self.store.put(
                                    "input",
                                    "verification",
                                    {"hash": self.store.read("input", "workbook")["hash"]},
                                )
            finally:
                if len(self.notes) < 20:
                    self.notes.append(self.browser.evidence())
            if verify or next(self.store.rows("job", "captured"), None) is None:
                break
            # Verification deliberately starts in a fresh browser context.
        unfinished = any(next(self.store.rows("job", s), None) for s in ("pending", "captured"))
        self.reason = (
            "inventory_unit_budget" if unfinished and self.pages_this_run >= self.request.max_pages else ""
        )

    def operation_rows(self):
        emitted = 0
        for unit in self.store.rows("job", "verified"):
            if unit["kind"] != "worksheet":
                continue
            for query in queries(unit["metadata"], self.limits.modes):
                if emitted >= self.limits.max_operations:
                    self.status, self.reason = "partial", "operation_limit"
                    return
                emitted += 1
                recipe = CollectionRecipe(
                    url=self.request.recipe.url,
                    adapter="tableau",
                    tableau=query,
                    access_binding=self.transport.native.binding if self.transport.native else "",
                    tableau_state_hash=self.state_hash(unit["metadata"]),
                )
                yield {
                    "id": fingerprint(recipe.model_dump()),
                    "recipe": recipe.model_dump(),
                    "unit": unit["id"],
                    "metadata_hash": unit["metadata_hash"],
                    "inventory_contract": fingerprint(self.contract),
                }

    def state_hash(self, metadata):
        # Domain/column permissions may be limited; only hash a fully observed selection.
        if "value" not in metadata["filters"] or "value" not in metadata["parameters"]:
            return ""
        state = {
            "workbook": self.store.read("input", "workbook")["metadata"]["name"],
            "sheet": metadata["sheet"],
            "worksheet": metadata["name"],
            "filters": [{k: v for k, v in f.items() if k != "domain"} for f in metadata["filters"]["value"]],
            "parameters": [
                {k: p[k] for k in ("name", "type", "current")} for p in metadata["parameters"]["value"]
            ],
        }
        return fingerprint(state)

    def report(self):
        counts = dict(
            self.store.db.execute("SELECT status,count(*) FROM entries WHERE kind='job' GROUP BY status")
        )
        sheets = self.store.db.execute(
            "SELECT count(*) FROM entries WHERE kind='job' AND key LIKE 'sheet:%'"
        ).fetchone()[0]
        worksheets = self.store.count("job") - sheets
        issues = sum(len(unit["issues"]) for unit in self.store.rows("job"))
        complete = bool(self.expected_sheets and self.expected_worksheets) and (
            sheets == self.expected_sheets
            and worksheets == self.expected_worksheets
            and counts.get("verified", 0) == sheets + worksheets
            and not issues
            and self.root_verified()
        )
        if complete and self.status != "failed":
            self.status, self.reason = "complete", ""
        elif not self.reason:
            self.reason = (
                "published_sheet_limit"
                if sheets < self.expected_sheets
                else "worksheet_limit"
                if worksheets < self.expected_worksheets
                else "metadata_incomplete"
                if issues
                else "inventory_verification_pending"
                if worksheets
                else "no_matching_reader_interfaces"
            )
        artifacts = {
            "inventory": export_jsonl(
                self.directory / "inventory.jsonl", (clean(x) for x in self.store.rows("job"))
            ),
            "operations": export_jsonl(self.directory / "operations.private.jsonl", self.operation_rows()),
            "workbook": export_jsonl(
                self.directory / "workbook.jsonl", (clean(x) for x in self.store.rows("input"))
            ),
        }
        result = {
            "schema_version": 1,
            "status": self.status,
            "reason": self.reason,
            "accepted": self.status == "complete",
            "source": safe_url(self.request.recipe.url),
            "coverage": "selected_published_reader_interfaces_verified",
            "inventory_contract": fingerprint(self.contract),
            "states": counts,
            "selected_sheets": self.expected_sheets,
            "selected_worksheets": self.expected_worksheets,
            "observed_sheets": sheets,
            "observed_worksheets": worksheets,
            "metadata_issues": issues,
            "operations": artifacts["operations"]["rows"],
            "pages_this_run": self.pages_this_run,
            "verified_units_this_run": self.replayed,
            "metrics": self.transport.stats(),
            "elapsed_seconds": round(time.monotonic() - self.started, 3),
            "browser": self.notes,
            "artifacts": artifacts,
            "limitations": [
                "Only SDK-published sheets and their declared worksheets/readers are inventoried; this is not whole-site completeness.",
                "Verified metadata is not collected data; each reader job independently validates its rows.",
                "Catalog comparisons are observations across contexts, not an atomic server snapshot.",
            ],
        }
        with self.store.transaction():
            self.store.put("runtime", "state", {"status": self.status, "reason": self.reason})
        atomic_write(self.directory / "job.json", json.dumps(result, indent=2))
        return result

    async def run(self):
        self.configure_access()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        no_symlink(self.directory)
        no_symlink(self.directory / "job.lock")
        with FileLock(self.directory / "job.lock", timeout=0):
            self.store = AcquisitionStore(self.directory, self.limits, name="job")
            try:
                marker = self.store.get("tableau_inventory_codec")
                if marker != 1 and (
                    marker is not None or self.store.db.execute("SELECT count(*) FROM meta").fetchone()[0]
                ):
                    raise ValueError("Unrecognized Tableau inventory checkpoint")
                self.contract = {
                    "codec": 1,
                    "url": self.request.recipe.url,
                    "policy": self.limits.semantic(),
                    "profile": self.transport.profile.data["id"] if self.transport.profile else None,
                    "native": self.transport.native.contract if self.transport.native else None,
                }
                old = self.store.get("contract")
                if old and old != self.contract:
                    raise ValueError("Tableau inventory scope or credential identity changed")
                self.store.validate()
                self.validate_units()
                with self.store.transaction():
                    self.store.set("tableau_inventory_codec", 1)
                    self.store.set("contract", self.contract)
                    for item in self.store.rows("job"):
                        limited = any(x["reason"] == "metadata_limit" for x in item["issues"])
                        retry = self.request.retry_failed and (item["issues"] or item["status"] == "blocked")
                        if retry or limited and any(a > b for a, b in zip(self.bounds(), item["bounds"])):
                            item.update(status="pending", previous=item["metadata"], failures=0)
                            self.store.put("job", item["id"], item)
                            self.store.put("input", "verification", {"hash": None})
                    self.expand()
                state = self.store.read("runtime", "state", {})
                self.status = (
                    "failed"
                    if state.get("status") == "failed" and not self.request.retry_failed
                    else "partial"
                )
                if self.status == "failed":
                    self.reason = state["reason"]
                    return self.report()
                if self.root_verified() and not any(
                    next(self.store.rows("job", s), None) for s in ("pending", "captured")
                ):
                    return self.report()
                try:
                    async with asyncio.timeout(self.request.max_seconds):
                        await self.collect()
                except TableauApiError as exc:
                    self.reason = (
                        "fetch:" + self.browser.access_failure
                        if self.browser and self.browser.access_failure
                        else str(exc)
                    )
                    self.status = "partial" if exc.permission or exc.limit else "failed"
                except TimeoutError:
                    self.reason = "inventory_time_budget"
                except AcquisitionLimit as exc:
                    self.reason = str(exc)
                except ValueError as exc:
                    self.status, self.reason = "failed", str(exc)
                return self.report()
            finally:
                self.store.close()

    def root_verified(self):
        root = self.store.read("input", "workbook")
        return bool(root and self.store.read("input", "verification", {}).get("hash") == root["hash"])

    def validate_units(self):
        """A sealed entry must also belong to this inventory's reader tree."""
        started = time.monotonic()
        root = self.store.read("input", "workbook")
        if root and root.get("hash") != fingerprint(root.get("metadata")):
            raise ValueError("Tableau workbook metadata hash changed")
        published = {x["name"] for x in named_items(root["metadata"]["published"])} if root else set()
        verified = self.store.read("input", "verification", {}).get("hash")
        if verified and (not root or verified != root["hash"]):
            raise ValueError("Tableau workbook verification changed")
        for unit in self.store.rows("job"):
            if time.monotonic() - started > self.limits.max_validation_seconds:
                raise ValueError("Tableau inventory validation time limit exceeded")
            kind, sheet, ws = unit.get("kind"), unit.get("sheet"), unit.get("worksheet")
            if (
                kind not in {"sheet", "worksheet"}
                or sheet not in published
                or not isinstance(ws, str)
                or (kind == "sheet") != (ws == "")
                or unit.get("id") != self.key(kind, sheet, ws)
                or unit.get("status") not in {"pending", "captured", "verified", "blocked"}
                or not selected(sheet, self.limits.sheets)
            ):
                raise ValueError("Tableau inventory unit identity changed")
            metadata = unit.get("metadata")
            if (metadata is None and unit.get("status") in {"captured", "verified"}) or (
                unit.get("metadata_hash") != (fingerprint(metadata) if metadata is not None else None)
            ):
                raise ValueError("Tableau inventory metadata hash changed")
            if kind == "sheet":
                if unit["parent"] or metadata and metadata.get("name") != sheet:
                    raise ValueError("Tableau inventory sheet identity changed")
                if metadata:
                    named_items(metadata.get("worksheets"))
            else:
                parent = self.store.read("job", self.key("sheet", sheet))
                if (
                    unit["parent"] != self.key("sheet", sheet)
                    or not parent
                    or not parent["metadata"]
                    or ws not in {x["name"] for x in named_items(parent["metadata"]["worksheets"])}
                    or not selected(ws, self.limits.worksheets)
                    or metadata
                    and (metadata.get("name") != ws or metadata.get("sheet") != sheet)
                ):
                    raise ValueError("Tableau inventory worksheet identity changed")
                if metadata:
                    for _ in queries(metadata, self.limits.modes):
                        pass


async def inventory_once(request, directory, *, client=None, initial_access=None):
    worker = TableauInventory(request, directory, client=client)
    try:
        if initial_access:
            worker.transport.access.states.update(initial_access)
        return await worker.run()
    except BaseException as exc:
        exc.session_metrics = {
            "requests": worker.transport.requests,
            "response_bytes": worker.transport.bytes,
        }
        raise
    finally:
        await worker.transport.close()


async def inventory_tableau(request: TableauInventoryRequest, directory, *, client=None, initial_access=None):
    if request.session_repair:
        from .session_repair import harvest_with_repair

        return await harvest_with_repair(
            request, directory, client=client, initial_access=initial_access, collect_once=inventory_once
        )
    return await inventory_once(request, directory, client=client, initial_access=initial_access)
