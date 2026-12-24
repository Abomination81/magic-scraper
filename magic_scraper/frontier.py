"""Cross-source resource discovery with atomic outcomes and a durable frontier."""

import asyncio
import hashlib
import json
import os
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

from bs4 import BeautifulSoup
from filelock import FileLock, Timeout as LockTimeout

from .artifacts import atomic_write, MAP_HTML
from .batch import no_symlink
from .batch_spec import digest
from .dataset_source import file_mark
from .discovery import Discovery, DOWNLOAD, WRITE
from .file_batch import export_jsonl, repaired_states
from .frontier_spec import FrontierRequest, ResourceItem, imported_items
from .spreadsheet_spec import named_spreadsheet
from .jsonl_spec import named_jsonlines
from .frontier_store import FrontierLimit, FrontierStore
from .recipes import canonical
from .transport import Transport
from .urls import clean, fetch_url, normalize_url, origin, safe_url
from .hub_urls import repository_link

EXECUTION = {
    "resources",
    "imports",
    "max_pages",
    "max_assets",
    "max_depth",
    "max_requests",
    "max_total_bytes",
    "max_resources",
    "max_resources_per_run",
    "max_seconds",
    "max_checkpoint_bytes",
    "max_record_bytes",
    "max_import_bytes",
    "max_import_line_bytes",
    "max_validation_seconds",
    "max_attempts",
    "retry_failed",
    "timeout",
    "delay",
}
RETRYABLE = {"network_error", "server_error", "rate_limited", "circuit_open"}
BLOCKED = {"authentication_required", "forbidden", "challenge", "robots_unavailable", "robots_disallow"}


class ResourceDiscovery(Discovery):
    """Parse exactly one resource, capturing children instead of consuming them."""

    def __init__(self, request, transport, item, depth, robots):
        super().__init__(request, transport=transport)
        self.children, self.titles, self.api_variants = [], {}, {}
        self.document_url = item.document_url or item.url
        self.robots = robots
        self.queue = deque([(item.url, depth, item.kind)])
        node = self.graph.node(item.kind, item.url)
        self.graph.nodes[node].attributes["document_url"] = item.document_url or item.url

    def enqueue(self, url, depth=0, kind="page", parent="", relation="links_to", evidence=""):
        super().enqueue(url, depth, kind, parent, relation, evidence)
        self.queue.clear()
        try:
            item = ResourceItem(
                url=url,
                kind="download" if DOWNLOAD.search(fetch_url(url)) else kind,
                title=self.titles.get(normalize_url(url), "")[:300],
                document_url=self.document_url if kind in {"script", "sourcemap"} else "",
                provenance={"relation": relation, "parent_node": parent, "evidence": evidence},
            )
        except ValueError:
            return
        self.children.append((item, depth))

    def inspect_html(self, html, url, depth, parent, content_hash=""):
        soup = BeautifulSoup(html, "html.parser")
        base = url
        tag = soup.find("base", href=True)
        if tag:
            try:
                base = normalize_url(tag["href"], url)
            except ValueError:
                pass
        for tag in soup.find_all("a", href=True)[:1000]:
            try:
                self.titles[normalize_url(tag["href"], base)] = tag.get_text(" ", strip=True)[:300]
            except ValueError:
                pass
        self.document_url = base
        super().inspect_html(html, url, depth, parent, content_hash)

    def inspect_js(self, source, source_url, context_url, depth, parent, content_hash=""):
        previous, self.document_url = self.document_url, context_url
        try:
            super().inspect_js(source, source_url, context_url, depth, parent, content_hash)
        finally:
            self.document_url = previous

    def add_api(self, candidate, source, evidence, parent="", operation_name="", state="candidate"):
        op = super().add_api(candidate, source, evidence, parent, operation_name, state)
        if op and candidate.method == "GET" and not candidate.unresolved and op.effect != "write":
            self.api_variants[candidate.url] = op
        return op

    def candidates(self):
        for item, depth in self.children:
            yield item, depth
        if self.request.probe_apis:
            for url, op in self.api_variants.items():
                yield (
                    ResourceItem(
                        url=url, kind="api", provenance={"operation": op.id, "evidence_ids": op.evidence_ids}
                    ),
                    min(
                        (r["depth"] for r in op.request_shape.get("openapi_response_links", [])),
                        default=self.current_depth,
                    ),
                )
            for op in self.catalog.operations.values():
                if op.method == "GET" and not op.unresolved and op.effect != "write" and op.stream is None:
                    yield (
                        ResourceItem(
                            url=self.raw_api_urls.get(op.id, op.url),
                            kind="api",
                            provenance={"operation": op.id, "evidence_ids": op.evidence_ids},
                        ),
                        min(
                            (r["depth"] for r in op.request_shape.get("openapi_response_links", [])),
                            default=self.current_depth,
                        ),
                    )


class ResourceFrontier:
    def __init__(self, request, output, *, client=None, initial_access=None):
        self.request, self.directory, self.client = request, Path(output).expanduser().absolute(), client
        self.store = self.transport = None
        self.started, self.processed, self.reason = time.monotonic(), 0, ""
        self.robots = {}
        self.resumed = False
        self.initial_access = initial_access or {}

    def contract(self):
        return {
            "codec": 1,
            "request": digest(
                canonical({k: v for k, v in self.request.model_dump().items() if k not in EXECUTION})
            ),
            "profile_identity": self.transport.profile.data["id"] if self.transport.profile else None,
        }

    def enqueue(self, item, depth=0, parent="", provenance=None):
        from .tableau_spec import is_view

        store, r = self.store, self.request
        if DOWNLOAD.search(fetch_url(item.url)):
            item = item.model_copy(update={"kind": "download"})
        old = store.read("task", item.id)
        if old is None:
            if store.count("task") >= r.max_resources:
                raise FrontierLimit("resource_limit")
            status, reason = "pending", ""
            if not self.transport.in_scope(item.url):
                status, reason = "excluded", "out_of_scope"
            elif WRITE.search(item.url):
                status, reason = "excluded", "potential_write_action"
            elif repository_link(item.url, r.hub_origins):
                status, reason = "hub", "native_repository_acquisition_required"
            elif item.kind == "download":
                status, reason = "download", "file_transfer_required"
            elif depth > r.max_depth:
                status, reason = "depth_boundary", "depth_limit"
            elif origin(item.url) in r.tableau_origins and is_view(item.url):
                status, reason = "tableau", "native_tableau_inventory_required"
            old = {
                "id": item.id,
                "item": item.model_dump(),
                "depth": depth,
                "status": status,
                "reason": reason,
                "attempts": 0,
                "retry_at": 0,
                "report": None,
                "titles": [item.title] if item.title else [],
            }
        else:
            if depth < old["depth"]:
                old["depth"] = depth
                if old["status"] == "depth_boundary" and depth <= r.max_depth:
                    old.update(status="pending", reason="")
                    if origin(item.url) in r.tableau_origins and is_view(item.url):
                        old.update(status="tableau", reason="native_tableau_inventory_required")
                # A shorter path changes the remaining depth for already found children.
                if old["status"] == "done":
                    old.update(status="pending", reason="shorter_path_requires_expansion")
            if item.title and item.title not in old["titles"]:
                old["titles"].append(item.title)
            old["item"]["required_fields"] = sorted(
                set(old["item"]["required_fields"]) | set(item.required_fields)
            )
        store.put("task", item.id, old)
        association = {
            "target": item.id,
            "parent": parent,
            "depth": depth,
            "source": provenance or {},
            "item": item.model_dump(),
        }
        store.put("association", digest(canonical(association)), association)
        return item.id

    def initialize(self):
        from .tableau_spec import is_view

        store, r = self.store, self.request
        self.resumed = store.get("contract") is not None
        if self.resumed:
            if store.get("contract") != self.contract():
                raise ValueError(
                    "Resource scope/capture/profile identity changed; use a new frontier directory"
                )
            store.validate()
        runtime = store.read("runtime", "state", {})
        saved_revision = runtime.get("profile_revision")
        profile = self.transport.profile
        saved_access = {**runtime.get("access", {}), **self.initial_access}
        if profile and saved_revision != profile.data["revision"]:
            saved_access = {**saved_access, **profile.data.get("access", {})}
        scoped = profile and profile.data.get("credential_policy") == "scoped"
        self.transport.access.states = (
            repaired_states(saved_access) if r.retry_failed and not scoped else saved_access
        )
        with store.transaction():
            if not self.resumed:
                store.set("contract", self.contract())
            for url in [r.url, *r.seed_urls]:
                self.enqueue(ResourceItem(url=url), provenance={"kind": "explicit_seed"})
            for item in r.resources:
                self.enqueue(item, provenance={"kind": "explicit_resource"})
            if r.conventional_documents:
                for path, kind in (("/sitemap.xml", "sitemap"), ("/openapi.json", "data")):
                    self.enqueue(
                        ResourceItem(url=origin(r.url) + path, kind=kind),
                        provenance={"kind": "conventional_document"},
                    )
            for spec in r.imports:
                path = Path(spec.path).expanduser().absolute()
                no_symlink(path)
                if not path.is_file() or path.stat().st_size > r.max_import_bytes:
                    raise ValueError("Resource import missing or exceeds max_import_bytes")
                mark = file_mark(path)
                with path.open("rb") as stream:
                    hashed = hashlib.file_digest(stream, "sha256").hexdigest()
                ident = digest(canonical([str(path), spec.kind, spec.base_url]))
                old = store.read("import", ident)
                if old and old["sha256"] != hashed:
                    raise ValueError("Resource import contents changed; use a new immutable import path")
                if not old:
                    count = 0
                    for item in imported_items(spec, r):
                        if time.monotonic() - self.started > r.max_validation_seconds:
                            raise ValueError("Resource import time limit exceeded")
                        self.enqueue(
                            item,
                            provenance={
                                "import": ident,
                                "sha256": hashed,
                                "path": str(path),
                                "kind": spec.kind,
                            },
                        )
                        count += 1
                    store.put(
                        "import",
                        ident,
                        {
                            "id": ident,
                            "path": str(path),
                            "kind": spec.kind,
                            "sha256": hashed,
                            "resources": count,
                        },
                    )
                if file_mark(path) != mark:
                    raise ValueError("Resource import changed while reading")
            # Materialize keys before updates; never mutate a live table cursor.
            keys = [
                key
                for (key,) in store.db.execute(
                    "SELECT key FROM entries WHERE kind='task' AND status IN ('depth_boundary','failed','blocked')"
                )
            ]
            for key in keys:
                task = store.read("task", key)
                if (
                    task["status"] == "depth_boundary"
                    and task["depth"] <= r.max_depth
                    or r.retry_failed
                    and task["status"] in {"failed", "blocked"}
                ):
                    task.update(status="pending", reason="")
                    if origin(task["item"]["url"]) in r.tableau_origins and is_view(task["item"]["url"]):
                        task.update(status="tableau", reason="native_tableau_inventory_required")
                    # Explicit retry creates a new bounded attempt cycle; cooldown persists.
                    if r.retry_failed:
                        task["attempts"] = 0
                    store.put("task", key, task)
            self.save_runtime()

    def save_runtime(self):
        profile = self.transport.profile
        self.store.put(
            "runtime",
            "state",
            {
                "access": self.transport.access.states,
                "profile_revision": profile.data["revision"] if profile else None,
            },
        )

    async def process(self, key, task):
        r, t = self.request, self.transport
        item = ResourceItem.model_validate(task["item"])
        policy = DiscoveryRequest_for_task(r, item.url)
        d = ResourceDiscovery(policy, t, item, task["depth"], self.robots)
        from .openapi_links import restore

        restore(d, self.store)
        d.current_depth = task["depth"]
        before = t.stats()
        await d.drain()
        report = d.report()
        obs = next(
            (o for o in reversed(report["observations"]) if o["requested_url"] == safe_url(item.url)), None
        )
        state = (
            obs["state"]
            if obs
            else next(
                (x["reason"] for x in report["deferred"] if x["url"] == safe_url(item.url)), "no_observation"
            )
        )
        if not obs and report["observations"]:
            robots_state = report["observations"][-1]["state"]
            if robots_state in RETRYABLE | BLOCKED | {"budget_exhausted"}:
                state = robots_state
        if state == "budget_exhausted":
            raise FrontierLimit("request_or_byte_budget")
        task["attempts"] += 1
        task["reason"] = state
        task["status"] = "done" if state == "accessible" else "blocked" if state in BLOCKED else "failed"
        content_type = (obs or {}).get("headers", {}).get("content-type", "").lower().split(";", 1)[0]
        if (
            named_spreadsheet("", content_type)
            or named_jsonlines("", content_type)
            or content_type.startswith(("image/", "audio/", "video/"))
            or content_type
            in {
                "application/pdf",
                "application/octet-stream",
                "application/zip",
                "application/gzip",
                "application/x-tar",
                "application/tar",
                "text/csv",
                "application/vnd.apache.parquet",
                "application/vnd.ms-excel",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            }
        ):
            if (obs or {}).get("status_code") == 200 and state in {"accessible", "truncated"}:
                task.update(status="download", reason="file_transfer_required")
        if state in RETRYABLE and task["attempts"] < r.max_attempts:
            task["status"] = "retry"
            cooldown = t.access.states.get(origin(item.url), {}).get("retry_at", 0)
            task["retry_at"] = max(cooldown, time.time() + min(60, 2 ** task["attempts"]))
        if task["status"] == "done":
            task["reason"] = ""
            if item.kind == "api":
                for op in d.catalog.operations.values():
                    if op.url == safe_url(item.url) and op.method == "GET" and op.response_kind != "unknown":
                        op.effect = "read"
                report = d.report()
        report["metrics"] = {
            "requests": t.requests - before["requests"],
            "response_bytes": t.bytes - before["response_bytes"],
        }
        task["report"] = report
        raw_observation = t.cache.get(fetch_url(item.url))
        if raw_observation and raw_observation.state == "accessible":
            location = urlsplit(raw_observation.url)
            if (
                location.hostname == "datasets-server.huggingface.co"
                and location.path == "/parquet"
                and len(parse_qs(location.query).get("dataset", [])) == 1
            ):
                task.update(
                    status="export",
                    reason="huggingface_conversion_manifest_required",
                    export_hint={
                        "url": raw_observation.url,
                        "adapter": "huggingface_parquet",
                        "not_before": 0,
                    },
                )
        if (
            raw_observation
            and raw_observation.status_code == 202
            and raw_observation.headers.get("location")
            and raw_observation.state == "accessible"
        ):
            from .exports import retry_at

            try:
                location = normalize_url(raw_observation.headers["location"], raw_observation.url)
            except ValueError:
                location = ""
            if location and t.in_scope(location) and not WRITE.search(location):
                task.update(
                    status="export",
                    reason="asynchronous_export_status_required",
                    export_hint={"url": location, "not_before": retry_at(raw_observation.headers)},
                )
                if not raw_observation.body.strip():
                    report["warnings"] = [
                        w for w in report.get("warnings", []) if w.get("reason") != "invalid_json"
                    ]
        with self.store.transaction():
            self.store.merge(report)
            self.store.put("task", key, task)
            for child, depth in d.candidates():
                # An observed API's own response need not schedule the same request again.
                if fetch_url(child.url) == fetch_url(item.url) and child.kind == "api":
                    continue
                self.enqueue(child, depth, key)
            self.save_runtime()
        self.processed += 1
        # Response bodies belong to one resource at a time; committed evidence is on disk.
        t.cache.clear()

    async def run(self):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        no_symlink(self.directory)
        no_symlink(self.directory / "frontier.lock")
        lock = FileLock(self.directory / "frontier.lock")
        try:
            lock.acquire(timeout=0)
        except LockTimeout:
            raise ValueError("Resource frontier is already locked") from None
        try:
            if not (self.directory / "frontier.sqlite3").exists() and any(
                p.name != "frontier.lock" for p in self.directory.iterdir()
            ):
                raise ValueError("New resource frontier requires an empty output directory")
            self.store = FrontierStore(self.directory, self.request)
            self.transport = Transport(self.request, client=self.client)
            self.initialize()
            while self.processed < self.request.max_resources_per_run:
                remaining = self.request.max_seconds - (time.monotonic() - self.started)
                if remaining <= 0:
                    self.reason = "run_time_budget"
                    break
                if (
                    self.transport.requests >= self.request.max_requests
                    or self.transport.bytes >= self.request.max_total_bytes
                ):
                    self.reason = "request_or_byte_budget"
                    break
                work = self.store.next_task(time.time())
                if not work:
                    break
                try:
                    async with asyncio.timeout(remaining):
                        await self.process(*work)
                except TimeoutError:
                    self.reason = "run_time_budget"
                    break
                except FrontierLimit as exc:
                    self.reason = str(exc)
                    break
            if self.processed >= self.request.max_resources_per_run and self.store.next_task(time.time()):
                self.reason = "resource_run_budget"
            if self.request.recover_links:
                from .frontier_recovery import recover

                recover(self)
            with self.store.transaction():
                self.save_runtime()
            return self.export()
        finally:
            if self.transport:
                await self.transport.close()
            if self.store:
                self.store.close()
            lock.release()

    def export(self):
        store, directory = self.store, self.directory
        counts = dict(
            store.db.execute("SELECT status,count(*) FROM entries WHERE kind='task' GROUP BY status")
        )
        artifacts = {}
        for name, kind in (
            ("resources", "task"),
            ("associations", "association"),
            ("recoveries", "recovery"),
            ("imports", "import"),
        ):
            artifacts[name] = export_jsonl(
                directory / (name + ".jsonl"), (clean(x) for x in store.rows(kind))
            )

        # Private, directly usable file queue preserves every referring source.
        def downloads():
            for assoc in store.rows("association"):
                task = store.read("task", assoc["target"])
                if task["status"] == "download":
                    yield {"url": task["item"]["url"], "provenance": assoc}

        artifacts["download_manifest"] = export_jsonl(directory / "downloads.private.jsonl", downloads())
        artifacts["api_catalog"] = stream_json(
            directory / "api-catalog.json", {"": (clean(x) for x in store.rows("api"))}
        )
        artifacts["site_graph"] = stream_json(
            directory / "site-graph.json",
            {
                "nodes": (clean(x) for x in store.rows("node")),
                "edges": (clean(x) for x in store.rows("edge")),
                "evidence": (clean(x) for x in store.rows("evidence")),
            },
        )
        from .event_contracts import catalog as event_catalog, export_sources

        from .openapi_contracts import catalog as openapi_catalog, export_sources as export_openapi

        declared = openapi_catalog(store.rows("node"))
        if declared:
            artifacts["openapi_catalog"] = stream_json(
                directory / "openapi-catalog.json", {"": iter(declared)}
            )
            artifacts.update(export_openapi(store.rows("node"), directory))

        contracts = event_catalog(store.rows("node"))
        if contracts:
            artifacts["event_catalog"] = stream_json(directory / "event-catalog.json", {"": iter(contracts)})
            artifacts.update(export_sources(store.rows("node"), directory))
        # The map preview is bounded independently; full JSON and SQLite retain every entry.
        from itertools import islice

        nodes = list(islice(store.rows("node"), 1000))
        ids = {n["id"] for n in nodes}
        edges = [
            e
            for e in islice(
                (e for e in store.rows("edge") if e["source"] in ids and e["target"] in ids), 3000
            )
        ]
        proofs = set(e for n in nodes for e in n["evidence_ids"])
        graph = clean(
            {
                "nodes": nodes,
                "edges": edges,
                "evidence": [store.read("evidence", e) for e in sorted(proofs)][:3000],
            }
        )
        data = json.dumps(graph).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
        html = MAP_HTML.replace("__GRAPH_DATA__", data).replace(
            "Discovered resources and evidence.",
            f"Preview: {len(nodes)} of {store.count('node')} nodes; full graph in site-graph.json.",
        )
        atomic_write(directory / "site-map.html", html)
        artifacts["site_map"] = {"path": str(directory / "site-map.html")}
        unfinished = sum(
            counts.get(k, 0) for k in ("pending", "retry", "failed", "blocked", "depth_boundary")
        )
        parse_limits = 0
        for task in store.rows("task"):
            report = task.get("report") or {}
            if (
                report.get("warnings")
                or any(
                    x["reason"] not in {"out_of_scope", "potential_write_action", "depth_limit"}
                    for x in report.get("deferred", [])
                )
                or report.get("coverage", {}).get("operations_omitted_by_limit")
            ):
                parse_limits += 1
        result = {
            "schema_version": 1,
            "status": "partial" if unfinished or parse_limits or self.reason else "complete",
            "scope": "observed scoped resources; files and asynchronous exports require acquisition",
            "whole_site_complete": False,
            "record_completeness": "not_evaluated",
            "frontier_exhausted": not unfinished and not parse_limits and not self.reason,
            "reason": self.reason,
            "resumed": self.resumed,
            "resumable": True,
            "resources": store.count("task"),
            "states": counts,
            "resources_this_run": self.processed,
            "resources_with_parser_limits": parse_limits,
            "associations": store.count("association"),
            "nodes": store.count("node"),
            "api_operations": store.count("api"),
            "checkpoint_payload_bytes": store.inventory["bytes"],
            "metrics": self.transport.stats(),
            "artifacts": artifacts,
        }
        atomic_write(directory / "frontier-report.json", json.dumps(clean(result), indent=2))
        return clean(result)


def DiscoveryRequest_for_task(request, url):
    from .models import DiscoveryRequest

    values = {k: v for k, v in request.model_dump().items() if k in DiscoveryRequest.model_fields}
    values.update(url=url, seed_urls=[], max_pages=1, max_assets=1, browser="off")
    return DiscoveryRequest.model_validate(values)


def stream_json(path, groups):
    no_symlink(path)
    tmp = path.with_name(path.name + ".tmp")
    no_symlink(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    hashed, size = hashlib.sha256(), 0
    try:
        with os.fdopen(fd, "wb") as stream:

            def emit(value):
                nonlocal size
                data = value.encode()
                stream.write(data)
                hashed.update(data)
                size += len(data)

            array = list(groups) == [""]
            emit("[" if array else "{")
            for index, (key, rows) in enumerate(groups.items()):
                if index:
                    emit(",")
                if not array:
                    emit(json.dumps(key) + ":[")
                for i, row in enumerate(rows):
                    emit(("," if i else "") + canonical(row))
                if not array:
                    emit("]")
            emit("]\n" if array else "}\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return {"path": str(path), "sha256": hashed.hexdigest(), "bytes": size}


async def crawl_resources(request: FrontierRequest, output_dir, *, client=None, initial_access=None):
    return await ResourceFrontier(request, output_dir, client=client, initial_access=initial_access).run()
