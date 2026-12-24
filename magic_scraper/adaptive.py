"""Adaptive Tableau partitions, durable collection and optional exact reference checks."""

import asyncio
import json
import os
import sqlite3
import time
from pathlib import Path

from filelock import FileLock, Timeout as LockTimeout
from pydantic import Field, model_validator

from .access import AccessController, REPAIR
from .artifacts import atomic_write
from .batch import harvest_batch, no_symlink
from .batch_spec import (
    BatchManifest,
    BatchOptions,
    BatchPartition,
    BatchRequest,
    TableauAxis,
    digest,
    read_json,
)
from .dataset_source import DatasetInput, valid_pointer
from .discovery import Discovery
from .metadata_store import MetadataStore
from .models import DiscoveryRequest, utcnow
from .recipes import CollectionRecipe, canonical
from .reconcile import ReconcileRequest, reconcile
from .sessions import ProfileLease
from .tableau_browser import TableauApiError, TableauBrowser
from .tableau_spec import TableauQuery, is_view
from .tableau_walk import choose, fingerprint


class AdaptiveRequest(BatchOptions):
    recipe: CollectionRecipe
    target_rows: int = Field(default=20_000, ge=1, le=1_000_000_000)
    candidate_filters: list[str] = Field(default_factory=list, max_length=100)
    max_depth: int = Field(default=5, ge=0, le=10)
    max_domain_values: int = Field(default=2000, ge=1, le=100_000)
    max_filters: int = Field(default=100, ge=1, le=1000)
    max_nodes: int = Field(default=1000, ge=1, le=10_000)
    max_probes_per_run: int = Field(default=20, ge=1, le=20_000)
    probe_seconds: float = Field(default=90, ge=0.1, le=600)
    reference: DatasetInput | None = None
    require_complete_reference: bool = True
    identity_paths: list[str] = Field(default_factory=list, max_length=20)
    require_unique_identities: bool = False
    max_difference_bytes: int = Field(default=1024**3, ge=1, le=10 * 1024**4)

    @model_validator(mode="after")
    def contract(self):
        if (
            self.recipe.method != "GET"
            or self.recipe.adapter not in ("auto", "tableau")
            or not is_view(self.recipe.url)
        ):
            raise ValueError("Adaptive collection requires a Tableau published-view recipe")
        if self.recipe.expected_count is not None:
            raise ValueError(
                "Adaptive collection reads and binds each selection's count; omit expected_count"
            )
        if len(set(self.candidate_filters)) != len(self.candidate_filters) or any(
            not f or len(f) > 1000 for f in self.candidate_filters
        ):
            raise ValueError("Candidate filter names must be unique, nonempty and bounded")
        if len(set(self.identity_paths)) != len(self.identity_paths):
            raise ValueError("Identity pointers must be unique")
        for p in self.identity_paths:
            valid_pointer(p)
        if self.require_unique_identities and not self.identity_paths:
            raise ValueError("Identity uniqueness requires identity_paths")
        return self

    def identity(self):
        value = {
            k: self.model_dump()[k]
            for k in (
                "recipe",
                "target_rows",
                "candidate_filters",
                "max_depth",
                "max_domain_values",
                "max_filters",
                "reference",
                "require_complete_reference",
                "identity_paths",
                "require_unique_identities",
            )
        }
        if self.require_complete_reference:
            value.pop("require_complete_reference")
        return value


def query_for(request, path):
    q = (request.recipe.tableau or TableauQuery()).model_dump()
    order = q.get("selection_order") or (
        [{"kind": "parameter", "name": n} for n in sorted(q["parameters"])]
        + [{"kind": "filter", "name": f["field"]} for f in q["filters"]]
    )
    for field, value in path:
        if any(f["field"] == field for f in q["filters"]):
            raise ValueError("Adaptive path overwrites a fixed/previous filter")
        q["filters"].append({"field": field, "values": [value]})
        order.append({"kind": "filter", "name": field})
    q["selection_order"] = order
    return TableauQuery.model_validate(q)


def observation_fingerprint(obs):
    metadata = obs["metadata"]
    total, pages = metadata["total"], metadata["pages"]
    if (
        type(total) is not int
        or total < 0
        or type(pages) is not int
        or (total == 0 and pages != 0)
        or (total > 0 and not 1 <= pages <= total)
    ):
        raise ValueError("Invalid adaptive reader counts")
    domains = obs["domains"]
    if not isinstance(domains, list) or len({d["field"] for d in domains}) != len(domains):
        raise ValueError("Invalid adaptive filter inventory")
    normalized = []
    for item in domains:
        item = json.loads(canonical(item))
        value = item.get("domain", {}).get("value")
        if value:
            if (
                type(value.get("count")) is not int
                or type(value.get("truncated")) is not bool
                or not isinstance(value.get("values"), list)
            ):
                raise ValueError("Invalid adaptive domain")
            value["values"].sort(key=canonical)
        normalized.append(item)
    return digest(
        canonical(
            [
                fingerprint({"state": metadata["state"], "domain": None}),
                {k: v for k, v in metadata.items() if k != "state"},
                sorted(normalized, key=lambda d: d["field"]),
            ]
        )
    )


def decision(request, path, obs):
    observation_fingerprint(obs)
    total = obs["metadata"]["total"]
    if total <= request.target_rows:
        return {"kind": "leaf", "reason": "within_target", "field": None, "values": []}
    if len(path) >= request.max_depth:
        return {"kind": "leaf", "reason": "depth_bound_oversized", "field": None, "values": []}
    candidates, rejected = [], []
    for item in obs["domains"]:
        name = item["field"]
        if any(f[0] == name for f in path) or any(
            f.field == name for f in (request.recipe.tableau or TableauQuery()).filters
        ):
            rejected.append({"field": name, "reason": "fixed_or_already_selected"})
            continue
        if request.candidate_filters and name not in request.candidate_filters:
            raise ValueError("Unexpected adaptive candidate filter")
        reason = item.get("reason") or item.get("domain", {}).get("error", {}).get("code")
        if reason:
            rejected.append({"field": name, "reason": reason})
            continue
        try:
            values = choose(TableauAxis(kind="filter", name=name), item.get("domain", {}).get("value"))
        except (ValueError, TableauApiError) as exc:
            rejected.append({"field": name, "reason": str(exc)})
            continue
        if len(values) < 2:
            rejected.append({"field": name, "reason": "no_partition_gain"})
            continue
        candidates.append((len(values), name, sorted(values, key=canonical)))
    if not candidates:
        return {
            "kind": "leaf",
            "reason": "no_usable_axis_oversized",
            "field": None,
            "values": [],
            "rejected": rejected,
        }
    _, field, values = min(candidates)
    return {
        "kind": "split",
        "reason": "smallest_complete_relevant_domain",
        "field": field,
        "values": values,
        "rejected": rejected,
    }


class AdaptiveStore(MetadataStore):
    def __init__(self, directory, request, profile_identity):
        self.directory, self.request = directory, request
        for name in (
            "adaptive.sqlite3",
            "adaptive.sqlite3-wal",
            "adaptive.sqlite3-shm",
            "plan.json",
            "report.json",
            "manifest.json",
            "source-change.json",
            "batch",
            "comparison",
        ):
            no_symlink(directory / name)
        path = directory / "adaptive.sqlite3"
        existing = path.exists()
        if not existing and any(p.name != "adaptive.lock" for p in directory.iterdir()):
            raise ValueError("Choose an empty adaptive directory")
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
        self.db = sqlite3.connect(path, timeout=5)
        try:
            if (
                existing
                and not self.db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
                ).fetchone()
            ):
                raise ValueError("Unrecognized adaptive checkpoint")
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.executescript("""
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS nodes(id TEXT PRIMARY KEY,parent TEXT REFERENCES nodes(id),path TEXT NOT NULL UNIQUE,depth INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'pending',observation TEXT,body_hash TEXT,fingerprint TEXT,decision TEXT,verified INTEGER NOT NULL DEFAULT 0,verification TEXT,verification_hash TEXT,reason TEXT NOT NULL DEFAULT '');
            CREATE INDEX IF NOT EXISTS nodes_frontier ON nodes(status,verified,depth,id);
            """)
            expected = digest(canonical([request.identity(), profile_identity]))
            saved = self.get("identity")
            if existing and not saved or saved and saved != expected:
                raise ValueError("Adaptive contract/profile changed; choose a new directory")
            if not saved:
                with self.db:
                    self.set("identity", expected)
                    self.set("phase", "discover")
                    self.set("access", {})
                    self.db.execute(
                        "INSERT INTO nodes(id,parent,path,depth) VALUES (?,NULL,'[]',0)", (digest("[]"),)
                    )
            plan = directory / "plan.json"
            if plan.exists() and json.loads(plan.read_text()) != request.identity():
                raise ValueError("Adaptive plan changed")
            self.validate()
            atomic_write(plan, json.dumps(request.identity(), indent=2))
        except BaseException:
            self.db.close()
            raise

    def validate(self):
        if (
            self.db.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
            or self.db.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ValueError("Adaptive database integrity failed")
        expected = {digest("[]")}
        keys = set()
        unfinished = False
        for (
            key,
            parent,
            path,
            depth,
            status,
            body,
            hashed,
            fp,
            choice,
            verified,
            verification,
            vhash,
            _,
        ) in self.db.execute("SELECT * FROM nodes"):
            keys.add(key)
            p = json.loads(path)
            if (
                key != digest(path)
                or path != canonical(p)
                or depth != len(p)
                or depth > self.request.max_depth
                or parent != (digest(canonical(p[:-1])) if p else None)
            ):
                raise ValueError("Adaptive path checkpoint corrupt")
            query_for(self.request, p)
            if status not in ("pending", "failed", "leaf", "split") or verified not in (0, 1):
                raise ValueError("Adaptive node status corrupt")
            if body:
                obs = json.loads(body)
                d = decision(self.request, p, obs)
                if (
                    digest(body) != hashed
                    or observation_fingerprint(obs) != fp
                    or json.loads(choice) != d
                    or status != d["kind"]
                ):
                    raise ValueError("Adaptive observation/decision checkpoint corrupt")
                expected.update(digest(canonical(p + [[d["field"], v]])) for v in d["values"])
            elif (
                status not in ("pending", "failed")
                or any(v is not None for v in (hashed, fp, choice))
                or verified
            ):
                raise ValueError("Adaptive node lacks observation")
            if verified:
                if (
                    not verification
                    or digest(verification) != vhash
                    or observation_fingerprint(json.loads(verification)) != fp
                ):
                    raise ValueError("Adaptive verification checkpoint corrupt")
            elif verification is not None or vhash is not None:
                raise ValueError("Uncommitted adaptive verification")
            unfinished |= not verified
        if (
            keys != expected
            or self.get("phase") not in ("discover", "verify", "planned", "source_changed")
            or self.get("phase") == "planned"
            and unfinished
        ):
            raise ValueError("Adaptive frontier/phase checkpoint corrupt")

    def commit(self, key, path, obs, verification):
        body = canonical(obs)
        fp = observation_fingerprint(obs)
        if len(body.encode()) > 10_000_000:
            raise ValueError("Adaptive observation exceeds checkpoint bound")
        if verification:
            previous = self.db.execute("SELECT fingerprint FROM nodes WHERE id=?", (key,)).fetchone()[0]
            if previous != fp:
                with self.db:
                    self.set("phase", "source_changed")
                    self.set(
                        "source_change",
                        {
                            "node": key,
                            "expected": previous,
                            "observed": fp,
                            "observation": obs,
                            "at": utcnow(),
                        },
                    )
                return
            with self.db:
                self.db.execute(
                    "UPDATE nodes SET verified=1,verification=?,verification_hash=?,reason='' WHERE id=?",
                    (body, digest(body), key),
                )
            return
        d = decision(self.request, path, obs)
        count = self.db.execute("SELECT count(*) FROM nodes").fetchone()[0]
        if count + len(d["values"]) > self.request.max_nodes:
            raise TableauApiError("adaptive_node_budget_raise_max_nodes", limit=True)
        with self.db:
            self.db.execute(
                "UPDATE nodes SET status=?,observation=?,body_hash=?,fingerprint=?,decision=?,reason='' WHERE id=?",
                (d["kind"], body, digest(body), fp, canonical(d), key),
            )
            for value in d["values"]:
                p = canonical(path + [[d["field"], value]])
                self.db.execute(
                    "INSERT INTO nodes(id,parent,path,depth) VALUES (?,?,?,?)",
                    (digest(p), key, p, len(path) + 1),
                )

    def details(self):
        rows = []
        for key, parent, path, status, body, choice, verified, reason in self.db.execute(
            "SELECT id,parent,path,status,observation,decision,verified,reason FROM nodes ORDER BY depth,id"
        ):
            obs = json.loads(body) if body else None
            rows.append(
                {
                    "id": key,
                    "parent": parent,
                    "path": json.loads(path),
                    "status": status,
                    "total": obs["metadata"]["total"] if obs else None,
                    "decision": json.loads(choice) if choice else None,
                    "verified": bool(verified),
                    "reason": reason,
                }
            )
        totals = []
        for row in rows:
            if row["status"] == "split":
                children = [r for r in rows if r["parent"] == row["id"]]
                actual = (
                    sum(r["total"] for r in children)
                    if all(r["total"] is not None for r in children)
                    else None
                )
                totals.append(
                    {
                        "node": row["id"],
                        "parent_rows": row["total"],
                        "child_rows": actual,
                        "matches": actual == row["total"],
                    }
                )
        return rows, totals

    def manifest(self):
        partitions = []
        for path, body in self.db.execute(
            "SELECT path,observation FROM nodes WHERE status='leaf' ORDER BY path"
        ):
            path = json.loads(path)
            metadata = json.loads(body)["metadata"]
            q = query_for(self.request, path).model_dump()
            q.update(sheet=metadata["state"]["sheet"], worksheet=metadata["state"]["worksheet"])
            recipe = self.request.recipe.model_dump()
            recipe.update(adapter="tableau", tableau=q, expected_count=metadata["total"])
            partitions.append(BatchPartition(recipe=recipe, selection={"filter:" + f: v for f, v in path}))
        return BatchManifest(
            partitions=partitions,
            identity_paths=["/values" + p for p in self.request.identity_paths],
            evidence={
                "kind": "adaptive_tableau",
                "plan_identity": self.get("identity"),
                "target_rows": self.request.target_rows,
                "snapshot_consistency": "unverified",
            },
        )

    def leaf_bindings(self, manifest):
        checks = []
        observations = self.db.execute("SELECT observation FROM nodes WHERE status='leaf' ORDER BY path")
        for part, (body,) in zip(manifest.partitions, observations):
            path = self.directory / "batch/jobs" / part.id / "tableau-metadata.json"
            no_symlink(path)
            actual = read_json(path, 10_000_000)[0]["metadata"]
            expected = json.loads(body)["metadata"]
            checks.append(
                {
                    "partition": part.id,
                    "matches": observation_fingerprint({"metadata": expected, "domains": []})
                    == observation_fingerprint({"metadata": actual, "domains": []}),
                }
            )
        return checks


async def harvest_adaptive(request: AdaptiveRequest, directory: Path):
    directory = directory.expanduser().absolute()
    no_symlink(directory)
    if request.reference and (
        Path(request.reference.path).resolve().is_relative_to(directory.resolve())
        or directory.resolve().is_relative_to(Path(request.reference.path).resolve())
    ):
        raise ValueError("Use an adaptive output directory separate from the reference")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    no_symlink(directory / "adaptive.lock")
    lock = FileLock(directory / "adaptive.lock", timeout=0)
    try:
        lock.acquire()
    except LockTimeout:
        return {"status": "busy", "reason": "Another process owns this adaptive collection"}
    store = None
    started = time.monotonic()
    metrics = {"requests": 0, "response_bytes": 0, "probes_this_run": 0}
    deferred = []
    batch = None
    comparison = None
    try:
        profile = None
        if request.collection.access_profile:
            lease = ProfileLease(request.collection.access_profile, request.collection.profiles_dir)
            try:
                profile = lease.metadata()
            finally:
                lease.close()
        store = AdaptiveStore(directory, request, profile["identity"] if profile else None)
        access = AccessController(store.get("access", {}))
        revision = profile["revision"] if profile else None
        if request.collection.retry_failed or store.get("profile_revision") != revision:
            access.states = {
                host: {k: v for k, v in state.items() if k == "retry_at" or k == "kind" and v not in REPAIR}
                for host, state in access.states.items()
            }
            with store.db:
                store.db.execute("UPDATE nodes SET status='pending',reason='' WHERE status='failed'")
        with store.db:
            store.set("profile_revision", revision)
        attempted = set()
        while store.get("phase") in ("discover", "verify"):
            phase = store.get("phase")
            condition = "status='pending'" if phase == "discover" else "verified=0"
            candidates = store.db.execute(
                f"SELECT id,path FROM nodes WHERE {condition} ORDER BY depth,id"
            ).fetchall()
            if not candidates:
                if (
                    phase == "discover"
                    and store.db.execute("SELECT 1 FROM nodes WHERE status='failed'").fetchone()
                ):
                    break
                with store.db:
                    store.set("phase", "verify" if phase == "discover" else "planned")
                continue
            node = next((r for r in candidates if (phase, r[0]) not in attempted), None)
            if node is None:
                break
            seconds = request.max_seconds - (time.monotonic() - started)
            remaining_requests = request.max_requests - metrics["requests"]
            remaining_bytes = request.max_total_bytes - metrics["response_bytes"]
            if (
                metrics["probes_this_run"] >= request.max_probes_per_run
                or seconds < 0.1
                or remaining_requests < 1
                or remaining_bytes < 1024
            ):
                deferred.append({"reason": "adaptive_probe_request_byte_or_time_budget"})
                break
            gate = access.gate(request.recipe.url)
            if gate:
                deferred.append({"reason": "access:" + gate})
                break
            key, raw = node
            path = json.loads(raw)
            attempted.add((phase, key))
            metrics["probes_this_run"] += 1
            opts = request.collection
            policy = DiscoveryRequest(
                url=request.recipe.url,
                access_profile=opts.access_profile,
                profiles_dir=opts.profiles_dir,
                allowed_hosts=opts.allowed_hosts,
                allow_private=opts.allow_private,
                respect_robots=opts.respect_robots,
                max_requests=min(5000, opts.max_requests, remaining_requests),
                max_total_bytes=min(200_000_000, opts.max_total_bytes, remaining_bytes),
                max_response_bytes=opts.max_response_bytes,
                delay=opts.delay,
                timeout=opts.timeout,
                browser=opts.browser,
                probe_apis=False,
            )
            discovery = Discovery(policy)
            discovery.transport.access.states.update(access.states)
            browser = TableauBrowser(
                discovery, timeout=opts.timeout, mode=opts.browser, binding=request.recipe.access_binding
            )
            try:
                seconds = min(seconds, request.probe_seconds, opts.max_seconds)
                async with asyncio.timeout(seconds):
                    async with browser:
                        obs = await browser.call(
                            "adaptive_probe",
                            timeout_seconds=seconds,
                            query=query_for(request, path).model_dump(),
                            pageSize=request.recipe.page_size,
                            targetRows=request.target_rows,
                            maxValues=request.max_domain_values,
                            maxFilters=request.max_filters,
                            candidateFilters=request.candidate_filters,
                        )
                store.commit(key, path, obs, phase == "verify")
            except (TableauApiError, TimeoutError, ValueError) as exc:
                reason = "adaptive_probe_timeout" if isinstance(exc, TimeoutError) else str(exc)
                retryable = (
                    isinstance(exc, TimeoutError)
                    or isinstance(exc, TableauApiError)
                    and (exc.limit or exc.permission)
                )
                with store.db:
                    if phase == "discover":
                        store.db.execute(
                            "UPDATE nodes SET status=?,reason=? WHERE id=?",
                            ("pending" if retryable else "failed", reason, key),
                        )
                    else:
                        store.db.execute("UPDATE nodes SET reason=? WHERE id=?", (reason, key))
                deferred.append({"node": key, "reason": reason})
            finally:
                await discovery.transport.close()
                stats = discovery.transport.stats()
                metrics["requests"] += stats["requests"]
                metrics["response_bytes"] += stats["response_bytes"]
                access.states.update(stats["access"]["origin_states"])
                with store.db:
                    store.set("access", access.states)
        store.validate()
        nodes, counts = store.details()
        phase = store.get("phase")
        manifest_path = directory / "manifest.json"
        if phase == "planned":
            manifest = store.manifest()
            atomic_write(manifest_path, manifest.model_dump_json(indent=2))
            seconds = request.max_seconds - (time.monotonic() - started)
            remaining_requests = request.max_requests - metrics["requests"]
            remaining_bytes = request.max_total_bytes - metrics["response_bytes"]
            if seconds >= 0.1 and remaining_requests >= 1 and remaining_bytes >= 1024:
                batch = await harvest_batch(
                    BatchRequest(
                        manifest=manifest,
                        collection=request.collection,
                        max_partitions_per_run=request.max_partitions_per_run,
                        max_requests=remaining_requests,
                        max_total_bytes=remaining_bytes,
                        max_seconds=seconds,
                        max_records=request.max_records,
                        max_output_bytes=request.max_output_bytes,
                    ),
                    directory / "batch",
                )
                metrics["requests"] += batch.get("metrics", {}).get("requests", 0)
                metrics["response_bytes"] += batch.get("metrics", {}).get("response_bytes", 0)
                if batch["status"] == "complete" and request.reference:
                    comparison = reconcile(
                        ReconcileRequest(
                            reference=request.reference,
                            candidate={"path": str(directory / "batch")},
                            require_complete_sources=request.require_complete_reference,
                            identity_paths=request.identity_paths,
                            require_unique_identities=request.require_unique_identities,
                            max_output_bytes=request.max_difference_bytes,
                        ),
                        directory / "comparison",
                    )
            else:
                deferred.append({"reason": "adaptive_collection_shared_budget"})
        elif manifest_path.exists():
            manifest_path.unlink()
        if phase == "source_changed":
            atomic_write(directory / "source-change.json", json.dumps(store.get("source_change"), indent=2))
        all_counts = all(c["matches"] for c in counts)
        complete = batch is not None and batch["status"] == "complete"
        bindings = store.leaf_bindings(manifest) if complete else []
        bound = complete and all(b["matches"] for b in bindings)
        identities_present = (
            not request.identity_paths or complete and batch["overlap"]["missing_identity_rows"] == 0
        )
        if complete and request.require_unique_identities:
            overlap = batch["overlap"]
            unique = (
                overlap["distinct_identities"] == overlap["rows"] and overlap["missing_identity_rows"] == 0
            )
        else:
            unique = not request.require_unique_identities
        accepted = (
            complete
            and all_counts
            and bound
            and identities_present
            and unique
            and (
                comparison is None
                if request.reference is None
                else bool(comparison and comparison.get("accepted"))
            )
        )
        report = {
            "schema_version": 1,
            "at": utcnow(),
            "status": "complete"
            if accepted
            else "incomplete"
            if complete
            and (
                not all_counts
                or not bound
                or not identities_present
                or not unique
                or comparison
                and comparison.get("status") == "complete"
                and not comparison.get("accepted")
            )
            else "partial",
            "accepted": accepted,
            "phase": phase,
            "coverage": "verified_context_counts_and_completed_leaf_readers"
            if not request.reference
            else "reference_comparison_required",
            "snapshot_consistency": "unverified",
            "metrics": metrics,
            "checks": {
                "parent_child_counts": all_counts,
                "leaf_acquisition_complete": complete,
                "leaf_selection_metadata": bound,
                "identity_values_present": identities_present,
                "identity_uniqueness": unique,
                "reference_comparison": comparison.get("accepted") if comparison else None,
            },
            "nodes": nodes,
            "count_checks": counts,
            "leaf_selection_checks": bindings,
            "oversized_leaves": [
                n["id"] for n in nodes if n["status"] == "leaf" and n["total"] > request.target_rows
            ],
            "deferred": deferred,
            "batch": batch,
            "comparison": comparison,
            "artifacts": {
                "report": str(directory / "report.json"),
                "database": str(directory / "adaptive.sqlite3"),
                "plan": str(directory / "plan.json"),
                **({"manifest": str(manifest_path)} if manifest_path.exists() else {}),
            },
            "limitations": [
                "Automatic categorical partitions preserve existing selections. Parameters, ranges, and unsupported/empty/truncated domains are not invented.",
                "Target rows is a preference; unsplittable/depth-limited leaves remain explicit and can still be collected.",
                "Parent/child count equality does not prove identical records, source truth, or an atomic snapshot. Supply a completed reference for exact comparison.",
                "Source changes need a new generation; completed local reuse does not refresh remote observations.",
                "Private source artifacts are plaintext. Local integrity checks, aggregation and exports can outlast acquisition deadlines; browser bytes are counted after transfer.",
            ],
        }
        atomic_write(directory / "report.json", json.dumps(report, indent=2))
        return {
            k: v for k, v in report.items() if k not in ("nodes", "count_checks", "leaf_selection_checks")
        } | {
            "contexts": len(nodes),
            "verified_contexts": sum(n["verified"] for n in nodes),
            "leaf_jobs": sum(n["status"] == "leaf" for n in nodes),
        }
    finally:
        if store:
            store.db.close()
        lock.release()
