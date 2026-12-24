"""Discover metadata and repeatable read paths; independently verify fresh contexts."""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from . import __version__
from .access_spec import AccessDiscoveryRequest
from .access_dialog_ui import CONTROL_CONTEXT, DIALOG_INVENTORY, FINAL_ACTION, OPEN_DIALOG, download_route
from .apis import record_summary
from .artifacts import atomic_write
from .discovery import Discovery
from .explore import Branch, Explorer, ExploreRequest, fingerprint
from .models import DiscoveryRequest, utcnow
from .urls import clean, digest, safe_url


def identity(value):
    return digest(json.dumps(value, sort_keys=True, ensure_ascii=False))


def endpoint(url):
    """Persist endpoint structure, never transient query values or Tableau handles."""
    p = urlsplit(safe_url(url))
    path = re.sub(r"/(sessions|tilecache)/[^/]+", r"/\1/{runtime}", p.path)
    return urlunsplit((p.scheme, p.netloc, path, "", ""))


def tableau_url(url):
    return bool(re.search(r"/(?:t/[^/]+/)?views/[^/]+/[^/]+", urlsplit(url).path))


def contract(fields):
    return sorted(
        {
            (str(f.get("id", f.get("name", ""))), str(f.get("name", "")), str(f.get("type", "unknown")))
            for f in fields
        }
    )


def make_path(target, adapter, method, selector, fields=(), *, outcome="advertised", **details):
    recipe = {"entry_url": safe_url(target), "adapter": adapter, "method": method, **selector}
    return {
        "id": identity(recipe),
        "recipe": recipe,
        "fields": list(fields),
        "outcome": outcome,
        "details": details,
        "verification": "not_checked",
    }


class AccessExploreRequest(ExploreRequest):
    discover_dialogs: bool = True
    max_fields: int = 500


class MetadataDiscovery(Discovery):
    def enqueue(self, url, *args, **kwargs):
        if download_route(url):
            self.graph.node("download", url)
            return
        return super().enqueue(url, *args, **kwargs)


class MetadataBranch(Branch):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Keep this metadata adapter's download guard in the Playwright route path.
        self.native_admission = False

    async def route(self, route):
        if self.e.request.discover_dialogs and download_route(route.request.url):
            self.e.defer(
                self.active["action_id"], "dataset_download_blocked", url=endpoint(route.request.url)
            )
            return await route.abort()
        return await super().route(route)

    async def collect(self, response, record):
        await super().collect(response, record)
        if record.get("access_state"):
            return
        try:
            if (
                not record.get("operation_id")
                and record.get("body_hash")
                and response.request.resource_type == "document"
                and "json" in response.headers.get("content-type", "")
            ):
                from .browser import ingest_exchange

                op = ingest_exchange(
                    self.e.discovery,
                    response.url,
                    response.request.method,
                    response.status,
                    await response.text(),
                    source=self.e.request.url,
                    content_type=response.headers.get("content-type", ""),
                    request_headers=await response.request.all_headers(),
                )
                if op:
                    record["operation_id"] = op.id
            if not record.get("operation_id"):
                return
            # Existing collector enforces response budgets before assigning operation_id.
            data = await response.json()
            if not 200 <= response.status < 300 or (
                isinstance(data, dict)
                and (
                    data.get("errors")
                    or data.get("error")
                    or data.get("errorCode")
                    or data.get("status") == "error"
                )
            ):
                return
            shape = record_summary(data)
            record["access_contract"] = {
                "fields": shape["fields"],
                "row_path": shape["row_path"],
                "populated": bool(shape["count"]),
            }
        except (ValueError, TypeError):
            return


class MetadataExplorer(Explorer):
    branch_class = MetadataBranch
    discovery_class = MetadataDiscovery

    def candidates(self, state, path):
        actions = list(super().candidates(state, path))
        actions.sort(
            key=lambda a: (
                not bool(re.search(r"view data|show fields|column", a["name"], re.I)),
                not bool(OPEN_DIALOG.search(a["name"])),
            )
        )
        yield from actions

    async def snapshot_page(self, branch, page, **kwargs):
        state = await super().snapshot_page(branch, page, **kwargs)
        frames = state["frames"]
        if not self.request.discover_dialogs:
            return state
        for frame in page.frames:
            snapshot = next((f for f in frames if f["url"] == frame.url), None)
            if snapshot is None:
                continue
            snapshot["dialogs"] = await frame.evaluate(
                DIALOG_INVENTORY, {"maxFields": self.request.max_fields}
            )
            for control in snapshot["controls"]:
                if not control["visible"] or not OPEN_DIALOG.search(control["name"]):
                    continue
                context = await frame.locator(control["selector"]).evaluate(CONTROL_CONTEXT)
                final = (
                    context["final"]
                    or control.get("download")
                    or (
                        context["inDialog"]
                        and FINAL_ACTION.fullmatch(control["name"])
                        and not context["opens"]
                    )
                )
                if final:
                    control["disabled"] = True
                elif not control["href"] or not download_route(control["href"]):
                    control["explicit_click"] = True
        state["id"] = fingerprint(frames)
        return state

    def save(self):
        paths = {}
        for event in self.network:
            op = self.discovery.catalog.operations.get(event.get("operation_id"))
            if op is None:
                continue
            action_id = event.get("action_id", "")
            steps = []
            if action_id:
                node = self.discovery.graph.nodes.get(self.action_nodes.get(action_id))
                if node is None:
                    continue  # Cannot reconstruct the triggering path.
                action = node.attributes["action"]
                parent = self.states.get(action["parent_state"])
                if parent is None:
                    continue
                steps = parent["path"] + [action]
            steps = [
                clean({k: a[k] for k in ("kind", "selector", "frame_path", "value", "target_id") if k in a})
                for a in steps
            ]
            shape = event.get("access_contract", {})
            fields = [{"id": n, "name": n, "type": "unknown"} for n in shape.get("fields", [])]
            selector = {
                "endpoint": endpoint(op.url),
                "query_parameters": sorted(op.query_parameters),
                "body_fields": sorted(op.body_fields),
                "operation": op.operation_name,
                "row_path": shape.get("row_path", op.row_path),
                "steps": steps,
            }
            path = make_path(
                self.request.url,
                "browser",
                op.method,
                selector,
                fields,
                outcome="observed" if fields and shape.get("populated") else "unresolved",
                replay="navigate entry_url and perform steps; let the page regenerate requests",
                bootstrap_actions=[clean(a.model_dump()) for a in self.request.actions],
                direct_http_replay="not_verified",
                pagination_hints=op.pagination_hints,
                response_hash=event.get("body_hash", ""),
            )
            paths[path["id"]] = path
        seen = {p["recipe"]["endpoint"] for p in paths.values()}
        for op in self.discovery.catalog.operations.values():
            if endpoint(op.url) in seen:
                continue
            path = make_path(
                self.request.url,
                "browser",
                op.method,
                {
                    "endpoint": endpoint(op.url),
                    "query_parameters": sorted(op.query_parameters),
                    "body_fields": sorted(op.body_fields),
                    "operation": op.operation_name,
                },
                [{"id": n, "name": n, "type": "unknown"} for n in op.response_fields],
                outcome="advertised",
                reason="Static declaration; triggering action unresolved",
            )
            paths[path["id"]] = path
        for state in self.states.values():
            steps = [
                clean({k: a[k] for k in ("kind", "selector", "frame_path", "value", "target_id") if k in a})
                for a in state["path"]
            ]
            for frame in state["frames"]:
                for dialog in frame.get("dialogs", []):
                    path = make_path(
                        self.request.url,
                        "browser",
                        "UI",
                        {
                            "steps": steps,
                            "frame_path": frame["frame_path"],
                            "dialog": dialog["title"],
                            "target_id": frame.get("target_id", "root"),
                        },
                        dialog["fields"],
                        outcome="advertised",
                        scope="dialog_column_and_format_options",
                        formats=dialog["formats"],
                        final_download_invoked=False,
                    )
                    paths[path["id"]] = path
        urls = {self.request.url}
        urls.update(n.url for n in self.discovery.graph.nodes.values() if n.url)
        for state in self.states.values():
            urls.update(f["url"] for f in state["frames"])
        deferred = sorted({d["reason"] for d in self.deferred})
        if self.frontier:
            deferred.append("unvisited_frontier")
        return {
            "paths": list(paths.values()),
            "targets": sorted(u for u in urls if tableau_url(u) and self.discovery.transport.in_scope(u)),
            "deferred": deferred,
            "engine": self.runtime.selected,
            "states": len(self.states),
            "actions": self.actions_executed,
            "requests": self.discovery.transport.requests,
            "bytes": self.discovery.transport.bytes,
        }


async def browser_pass(request, seconds, requests, byte_budget):
    # All DOM snapshots and concrete POST bodies are private temporary evidence, deleted on exit.
    with tempfile.TemporaryDirectory(prefix="magic-access-") as temp:
        settings = {k: getattr(request, k) for k in DiscoveryRequest.model_fields}
        settings.update(
            browser=request.browser,
            timeout=min(request.timeout, 60),
            max_seconds=max(1, seconds),
            max_requests=requests,
            max_total_bytes=byte_budget,
            requests_dir=str(Path(temp) / "requests"),
            max_states=request.max_states,
            max_actions=request.max_actions,
            max_action_depth=request.max_action_depth,
            form_values=request.form_values,
            allowed_read_posts=request.allowed_read_posts,
            discover_dialogs=request.discover_dialogs,
            follow_links=request.follow_links,
            discover_popups=request.discover_dialogs,
            max_fields=request.max_fields,
            static_discovery=True,
        )
        return await MetadataExplorer(AccessExploreRequest(**settings), Path(temp) / "explore").run()


def verify_paths(first, second):
    """A field declaration is not proof of row access, even when repeated."""
    by_id = {p["id"]: p for p in second}
    for path in first:
        other = by_id.get(path["id"])
        if other is None:
            path["verification"] = "not_rediscovered"
        elif path["outcome"] == other["outcome"] == "advertised" and path["details"].get("scope") in {
            "dialog_options",
            "dialog_column_and_format_options",
        }:
            path["verification"] = (
                "fresh_metadata_verified"
                if contract(path["fields"]) == contract(other["fields"])
                and path["details"].get("formats") == other["details"].get("formats")
                else "schema_changed"
            )
        elif path["outcome"] != "observed" or other["outcome"] != "observed":
            path["verification"] = "not_proven"
        elif (
            path["recipe"].get("adapter") == "tableau"
            and path["recipe"].get("parameters")
            and not (
                path["details"].get("parameter_state_confirmed")
                and other["details"].get("parameter_state_confirmed")
            )
        ):
            path["verification"] = "not_proven"
        elif not path["fields"]:
            path["verification"] = "capability_rechecked"
        elif path["recipe"].get("command") in {"access_dynamic_domain", "access_selected_marks"} and not all(
            p["details"].get("single_summary_row")
            and p["details"].get("summary_row_unchanged")
            and p["details"].get("filter_state_confirmed")
            and p["details"].get("parameter_state_confirmed")
            and (
                p["recipe"]["command"] != "access_selected_marks"
                or p["details"].get("mark_identity_confirmed")
            )
            and (
                p["recipe"]["command"] != "access_dynamic_domain"
                or p["details"].get("schema_binding_confirmed")
                and p["details"].get("singleton")
            )
            for p in (path, other)
        ):
            path["verification"] = "not_proven"
        elif contract(path["fields"]) != contract(other["fields"]):
            path["verification"] = "schema_changed"
        else:
            path["verification"] = "fresh_context_verified"
        if other:
            path["fresh_outcome"] = other["outcome"]
            path["contract_evidence"] = {
                "initial": identity(contract(path["fields"])),
                "fresh": identity(contract(other["fields"])),
            }
            path["fresh_read_evidence"] = {
                k: other["details"][k]
                for k in (
                    "row_count",
                    "row_count_limited",
                    "probe_rows",
                    "summary_rows",
                    "single_summary_row",
                    "singleton",
                    "domain_size",
                    "parameter_state_confirmed",
                    "schema_binding_confirmed",
                    "summary_row_unchanged",
                    "filter_state_confirmed",
                    "null_count",
                    "mark_identity_confirmed",
                    "code",
                    "http_status",
                    "permission",
                )
                if k in other["details"]
            }
    original = {p["id"] for p in first}
    for path in second:
        if path["id"] not in original:
            first.append({**path, "verification": "first_seen_during_verification"})
    return first


def field_index(paths):
    found = {}
    for path in paths:
        r = path["recipe"]
        for field in path["fields"]:
            scope = {
                k: r.get(k, "")
                for k in ("entry_url", "adapter", "worksheet", "source", "endpoint", "row_path")
            }
            field_id = field["id"]
            if r["adapter"] == "tableau":
                match = re.fullmatch(r"\[(.+)\]\.\[([^\]]+)\]", field_id)
                if match:
                    scope["source"], field_id = match.groups()
                    parts = field_id.split(":")
                    if len(parts) == 3 and parts[0] in {
                        "none",
                        "attr",
                        "avg",
                        "sum",
                        "min",
                        "max",
                        "count",
                        "cnt",
                        "usr",
                    }:
                        field_id = parts[1]
                if scope["source"]:
                    scope.pop("worksheet")  # The same native field can appear on multiple sheets.
            key = identity([scope, field_id])
            item = found.setdefault(
                key,
                {
                    "id": key,
                    "field": field,
                    "scope": scope,
                    "native_field_id": field_id,
                    "paths": [],
                    "verified_paths": [],
                },
            )
            item["paths"].append(path["id"])
            metadata = {
                key: field[key]
                for key in ("generated", "hidden", "calculated", "role", "column_type")
                if field.get(key) is not None
            }
            if metadata:
                item.setdefault("metadata", {}).update(metadata)
            if path["verification"] == "fresh_context_verified":
                item["verified_paths"].append(path["id"])
    return list(found.values())


async def discover_access(request: AccessDiscoveryRequest, output_dir: str | Path):
    from .access_tableau import tableau_pass

    output = Path(output_dir).expanduser().absolute()
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    if any(output.iterdir()):
        raise ValueError("Choose an empty access-discovery output directory")
    started = time.monotonic()
    remaining_requests, remaining_bytes = request.max_requests, request.max_total_bytes
    passes, paths, deferred, processed = [], [], [], set()
    queue = [(request.url, "tableau" if tableau_url(request.url) else "browser")]
    while queue:
        url, adapter = queue.pop(0)
        if (url, adapter) in processed:
            continue
        visited_urls = {item[0] for item in processed}
        if url not in visited_urls and len(visited_urls) >= request.max_targets:
            deferred.append("target_budget")
            continue
        processed.add((url, adapter))
        pair = []
        for attempt in range(2 if request.verify_fresh else 1):
            left = request.max_seconds - (time.monotonic() - started)
            if left < 1 or remaining_requests < 10 or remaining_bytes < 1024:
                deferred.append("global_discovery_budget")
                break
            # Reserve an equal opportunity for fresh verification of this target.
            seconds = left / (2 if request.verify_fresh and attempt == 0 else 1)
            if adapter == "browser" and request.max_targets > 1:
                seconds = min(seconds, request.max_seconds * 0.2)
            policy = request.model_copy(update={"url": url})
            runner = tableau_pass if adapter == "tableau" else browser_pass
            result = await runner(policy, seconds, remaining_requests, remaining_bytes)
            remaining_requests -= result["requests"]
            remaining_bytes -= result["bytes"]
            pair.append(result["paths"])
            passes.append(
                {k: v for k, v in result.items() if k not in ("paths", "targets")}
                | {
                    "target": safe_url(url),
                    "adapter": adapter,
                    "attempt": attempt + 1,
                    "isolated_context": True,
                }
            )
            deferred.extend(result["deferred"])
            for candidate in result.get("targets", []):
                if (candidate, "tableau") not in processed and (candidate, "tableau") not in queue:
                    queue.append((candidate, "tableau"))
            if adapter == "tableau" and not result["paths"] and attempt == 0:
                # A /views/... URL alone does not prove Tableau. Inspect ordinary pages too.
                if (url, "browser") not in processed:
                    queue.insert(0, (url, "browser"))
                break
        if pair:
            paths.extend(verify_paths(pair[0], pair[1]) if len(pair) == 2 else pair[0])
    if queue:
        deferred.append("target_budget")
    fields = field_index(paths)
    verified = sum(p["verification"] == "fresh_context_verified" for p in paths)
    report = {
        "schema_version": 1,
        "version": __version__,
        "created_at": utcnow(),
        "mode": "access_discovery_only",
        "url": safe_url(request.url),
        "status": "unavailable" if not paths else "partial" if deferred else "complete",
        "paths": paths,
        "fields": fields,
        "passes": passes,
        "deferred": sorted(set(deferred)),
        "verified_paths": verified,
        "metadata_verified_paths": sum(p["verification"] == "fresh_metadata_verified" for p in paths),
        "coverage": {
            "whole_site_complete": False,
            "all_rows_available": False,
            "fields_without_verified_path": sum(not f["verified_paths"] for f in fields),
            "unverified_generated_fields": sum(
                not f["verified_paths"] and f.get("metadata", {}).get("generated") is True for f in fields
            ),
            "unverified_nongenerated_fields": sum(
                not f["verified_paths"] and f.get("metadata", {}).get("generated") is False for f in fields
            ),
            "unverified_fields_without_classification": sum(
                not f["verified_paths"] and f.get("metadata", {}).get("generated") is None for f in fields
            ),
        },
        "replay_policy": {
            "allowed_hosts": request.allowed_hosts,
            "respect_robots": request.respect_robots,
            "required_profile": request.access_profile,
            "allowed_read_posts": [endpoint(u) for u in request.allowed_read_posts],
        },
        "limitations": [
            "Only bounded, observed read paths and published metadata are covered.",
            "Fresh verification compares access steps and field contracts, not dataset completeness.",
            "A one-row reader probe checks columns; row limits and publisher permissions still apply.",
            "Browser requests are regenerated by page actions; direct HTTP replay is not implied.",
            "Opaque signed path segments and dynamic CSS selectors may need a site adapter.",
        ],
        "elapsed_seconds": round(time.monotonic() - started, 2),
    }
    raw = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    atomic_write(output / "access-map.json", raw)
    atomic_write(output / "access-recipes.json", json.dumps(paths, indent=2, ensure_ascii=False) + "\n")
    atomic_write(
        output / "evidence-manifest.json",
        json.dumps(
            {
                "access-map.json": hashlib.sha256(raw.encode()).hexdigest(),
                "access-recipes.json": hashlib.sha256(
                    (output / "access-recipes.json").read_bytes()
                ).hexdigest(),
            },
            indent=2,
        ),
    )
    return {
        "status": report["status"],
        "paths": len(paths),
        "fields": len(fields),
        "verified_paths": verified,
        "metadata_verified_paths": report["metadata_verified_paths"],
        "fields_without_verified_path": report["coverage"]["fields_without_verified_path"],
        "passes": len(passes),
        "deferred": report["deferred"],
        "report": str(output / "access-map.json"),
    }
