"""Durable discovery and second-pass verification of dependent Tableau choices."""

import asyncio
import json
import os
import sqlite3
import time
from pathlib import Path

from filelock import FileLock, Timeout as LockTimeout
from pydantic import Field, model_validator

from .access import AccessController, REPAIR
from .artifacts import atomic_write, write_bundle
from .batch import no_symlink
from .batch_spec import BatchManifest, BatchPartition, TableauAxis, digest, native
from .discovery import Discovery
from .graph import SiteGraph
from .harvest import HarvestOptions
from .metadata_store import MetadataStore
from .models import Model, DiscoveryRequest, utcnow
from .recipes import CollectionRecipe, canonical
from .sessions import ProfileLease
from .tableau_browser import TableauBrowser, TableauApiError
from .tableau_spec import TableauQuery, is_view
from .urls import safe_url


class TableauWalkRequest(Model):
    recipe: CollectionRecipe
    axes: list[TableauAxis] = Field(min_length=1, max_length=10)
    collection: HarvestOptions = Field(default_factory=HarvestOptions)
    identity_paths: list[str] = Field(default_factory=list, max_length=20)
    comparison_paths: list[str] = Field(default_factory=list, max_length=100)
    max_nodes: int = Field(default=1000, ge=1, le=10_000)
    max_contexts_per_run: int = Field(default=20, ge=1, le=20_000)
    max_domain_values: int = Field(default=2000, ge=1, le=100_000)
    max_requests: int = Field(default=5000, ge=1, le=1_000_000)
    max_total_bytes: int = Field(default=1024**3, ge=1024, le=10 * 1024**4)
    max_seconds: float = Field(default=600, ge=0.1, le=86400)
    context_seconds: float = Field(default=90, ge=0.1, le=600)

    @model_validator(mode="after")
    def validate_walk(self):
        if (
            self.recipe.method != "GET"
            or self.recipe.adapter not in ("auto", "tableau")
            or not is_view(self.recipe.url)
        ):
            raise ValueError("Dependent discovery requires a Tableau published-view recipe")
        keys = [(a.kind, a.name) for a in self.axes]
        if len(keys) != len(set(keys)):
            raise ValueError("Dependent axes must be unique")
        for axis in self.axes:
            if axis.values and len({canonical(v) for v in axis.values}) != len(axis.values):
                raise ValueError("Requested axis choices must be unique")
        BatchManifest(
            partitions=[BatchPartition(recipe=self.recipe)],
            identity_paths=self.identity_paths,
            comparison_paths=self.comparison_paths,
        )
        return self

    def identity(self):
        return {
            "recipe": self.recipe.model_dump(),
            "axes": [a.model_dump() for a in self.axes],
            "identity_paths": self.identity_paths,
            "comparison_paths": self.comparison_paths,
        }


def path_key(path):
    return digest(canonical(path))


def query_for(request, path):
    q = (request.recipe.tableau or TableauQuery()).model_dump()
    axis_keys = {(a.kind, a.name) for a in request.axes}
    old_order = q.get("selection_order") or (
        [{"kind": "parameter", "name": n} for n in sorted(q["parameters"])]
        + [{"kind": "filter", "name": f["field"]} for f in q["filters"]]
    )
    q["parameters"] = {n: v for n, v in q["parameters"].items() if ("parameter", n) not in axis_keys}
    q["filters"] = [f for f in q["filters"] if ("filter", f["field"]) not in axis_keys]
    q["selection_order"] = [s for s in old_order if (s["kind"], s["name"]) not in axis_keys]
    for axis, value in zip(request.axes, path):
        if axis.kind == "parameter":
            q["parameters"][axis.name] = value
        else:
            q["filters"].append({"field": axis.name, "values": [value]})
        q["selection_order"].append({"kind": axis.kind, "name": axis.name})
    return TableauQuery.model_validate(q)


def fingerprint(observation):
    # SDK ordering is not domain membership. Preserve full originals separately.
    try:
        value = json.loads(canonical(observation))
        if any(not isinstance(value["state"][k], str) for k in ("workbook", "sheet", "worksheet")):
            raise ValueError("invalid_context_state")
        value["state"]["parameters"].sort(key=lambda p: p["name"])
        value["state"]["filters"].sort(key=lambda f: f["field"])
        for f in value["state"]["filters"]:
            f["applied"].sort(key=canonical)
        if value["domain"]:
            value["domain"]["values"].sort(key=canonical)
        return digest(canonical(value))
    except (KeyError, TypeError, AttributeError):
        raise ValueError("invalid_context_observation") from None


def choose(axis, domain):
    if (
        not isinstance(domain, dict)
        or type(domain.get("count")) is not int
        or type(domain.get("truncated")) is not bool
        or not isinstance(domain.get("values"), list)
    ):
        raise ValueError("invalid_domain_shape")
    if domain["truncated"]:
        raise TableauApiError("domain_truncated_raise_max_domain_values", limit=True)
    if domain["count"] != len(domain["values"]):
        raise ValueError("domain_count_mismatch")
    if not domain["count"]:
        # Tableau can return an empty array for unsupported multi-field filter domains.
        raise TableauApiError("empty_domain_not_proven_exhaustive", limit=True)
    values = [native(v) for v in domain["values"]]
    if axis.kind == "filter" and any(type(v) is not str for v in values):
        raise ValueError("categorical_domain_requires_string_native_values")
    if len({canonical(v) for v in values}) != len(values):
        raise ValueError("duplicate_domain_native_value")
    if axis.values is None:
        return values
    found = {canonical(v) for v in values}
    return [v for v in axis.values if canonical(v) in found]


class WalkStore(MetadataStore):
    def __init__(self, directory, request, access_identity):
        self.directory, self.request = directory, request
        for name in (
            "walk.lock",
            "walk.sqlite3",
            "walk.sqlite3-wal",
            "walk.sqlite3-shm",
            "walk-plan.json",
            "manifest.json",
            "partial-manifest.json",
        ):
            no_symlink(directory / name)
        path = directory / "walk.sqlite3"
        existing = path.exists()
        if not existing and any(p.name != "walk.lock" for p in directory.iterdir()):
            raise ValueError("Choose an empty walk directory")
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
        self.db = sqlite3.connect(path, timeout=5)
        try:
            if (
                existing
                and not self.db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
                ).fetchone()
            ):
                raise ValueError("Unrecognized walk database")
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.executescript("""
              CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS nodes(
                id TEXT PRIMARY KEY,parent TEXT REFERENCES nodes(id),depth INTEGER NOT NULL,path TEXT UNIQUE NOT NULL,
                status TEXT NOT NULL,observation TEXT,body_hash TEXT,fingerprint TEXT,choices TEXT,
                verified INTEGER NOT NULL DEFAULT 0,reason TEXT NOT NULL DEFAULT '',observed_at TEXT,
                verification TEXT,verification_hash TEXT,verified_at TEXT);
              CREATE INDEX IF NOT EXISTS nodes_frontier ON nodes(status,verified,depth,id);
            """)
            identity = digest(canonical([request.identity(), access_identity]))
            saved = self.get("identity")
            if existing and not saved:
                raise ValueError("Walk identity was not committed")
            if saved and saved != identity:
                raise ValueError("Walk recipe, axes or profile identity changed; choose a new directory")
            if not saved:
                with self.db:
                    self.set("identity", identity)
                    self.set("phase", "discover")
                    self.set("access", {})
                    self.db.execute(
                        "INSERT INTO nodes(id,parent,depth,path,status) VALUES (?,?,?,?,?)",
                        (path_key([]), None, 0, "[]", "pending"),
                    )
            self.validate()
            plan = directory / "walk-plan.json"
            if plan.exists() and json.loads(plan.read_text()) != request.identity():
                raise ValueError("Saved walk plan changed")
            atomic_write(plan, json.dumps(request.identity(), indent=2))
        except BaseException:
            self.db.close()
            raise

    def validate(self):
        if (
            self.db.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
            or self.db.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ValueError("Walk database integrity failed")
        rows = list(
            self.db.execute(
                "SELECT id,parent,depth,path,status,observation,body_hash,fingerprint,choices,verified,verification,verification_hash,verified_at FROM nodes"
            )
        )
        keys = {row[0] for row in rows}
        expected = {path_key([])}
        for (
            key,
            parent,
            depth,
            path,
            status,
            body,
            hashed,
            fp,
            choices,
            verified,
            verification,
            verification_hash,
            verified_at,
        ) in rows:
            path = json.loads(path)
            if (
                key != path_key(path)
                or depth != len(path)
                or depth > len(self.request.axes)
                or parent != (path_key(path[:-1]) if path else None)
            ):
                raise ValueError("Walk path checkpoint corrupt")
            if status not in ("pending", "failed", "expanded", "leaf") or verified not in (0, 1):
                raise ValueError("Walk status checkpoint corrupt")
            if status in ("expanded", "leaf"):
                if not body or digest(body) != hashed or fingerprint(json.loads(body)) != fp:
                    raise ValueError("Walk observation hash mismatch")
                selected = json.loads(choices)
                if status == "expanded":
                    if (
                        depth == len(self.request.axes)
                        or choose(self.request.axes[depth], json.loads(body)["domain"]) != selected
                    ):
                        raise ValueError("Walk domain choices checkpoint corrupt")
                    expected.update(path_key(path + [v]) for v in selected)
                elif depth != len(self.request.axes) or selected or json.loads(body)["domain"] is not None:
                    raise ValueError("Walk leaf checkpoint corrupt")
            elif body is not None or choices is not None or verified:
                raise ValueError("Uncommitted walk observation")
            if verified:
                if (
                    not verification
                    or digest(verification) != verification_hash
                    or fingerprint(json.loads(verification)) != fp
                    or not verified_at
                ):
                    raise ValueError("Walk verification evidence corrupt")
            elif verification is not None or verification_hash is not None or verified_at is not None:
                raise ValueError("Uncommitted walk verification")
        if keys != expected:
            raise ValueError("Walk frontier does not match observed choices")
        if self.get("phase") not in ("discover", "verify", "complete", "source_changed"):
            raise ValueError("Walk phase corrupt")
        if self.get("phase") == "complete" and any(
            r[4] not in ("expanded", "leaf") or not r[9] for r in rows
        ):
            raise ValueError("Completed walk has unfinished nodes")

    def commit(self, node, observations, verification=False):
        key, depth, path = node
        if not isinstance(observations, list) or len(observations) != depth + 1:
            raise ValueError("walk_prefix_count_mismatch")
        for index, obs in enumerate(observations):
            if not isinstance(obs, dict):
                raise ValueError("invalid_context_observation")
            fingerprint(obs)
            if index < len(self.request.axes):
                choose(self.request.axes[index], obs.get("domain"))
            elif obs.get("domain") is not None:
                raise ValueError("unexpected_leaf_domain")
            saved = self.db.execute(
                "SELECT fingerprint FROM nodes WHERE id=?", (path_key(path[:index]),)
            ).fetchone()
            if saved and saved[0] and saved[0] != fingerprint(obs):
                with self.db:
                    self.set("phase", "source_changed")
                    self.set(
                        "source_change",
                        {
                            "id": path_key(path[:index]),
                            "depth": index,
                            "expected_fingerprint": saved[0],
                            "actual_fingerprint": fingerprint(obs),
                            "observation": obs,
                            "at": utcnow(),
                        },
                    )
                raise ValueError("walk_source_domain_or_selection_changed")
        if verification:
            with self.db:
                self.db.execute(
                    "UPDATE nodes SET verified=1,reason=?,verification=?,verification_hash=?,verified_at=? WHERE id=?",
                    ("", canonical(observations[-1]), digest(canonical(observations[-1])), utcnow(), key),
                )
            return
        obs = observations[-1]
        choices = choose(self.request.axes[depth], obs["domain"]) if depth < len(self.request.axes) else []
        count = self.db.execute("SELECT count(*) FROM nodes").fetchone()[0]
        if count + len(choices) > self.request.max_nodes:
            raise TableauApiError("node_budget_raise_max_nodes", limit=True)
        body = canonical(obs)
        with self.db:
            self.db.execute(
                "UPDATE nodes SET status=?,observation=?,body_hash=?,fingerprint=?,choices=?,observed_at=?,reason=? WHERE id=?",
                (
                    "expanded" if depth < len(self.request.axes) else "leaf",
                    body,
                    digest(body),
                    fingerprint(obs),
                    canonical(choices),
                    utcnow(),
                    "",
                    key,
                ),
            )
            for value in choices:
                child = path + [value]
                self.db.execute(
                    "INSERT INTO nodes(id,parent,depth,path,status) VALUES (?,?,?,?,?)",
                    (path_key(child), key, depth + 1, canonical(child), "pending"),
                )

    def report(self, metrics, deferred, browser_notes):
        self.validate()
        phase = self.get("phase")
        rows = list(
            self.db.execute(
                "SELECT id,parent,depth,path,status,observation,body_hash,verified,reason,observed_at FROM nodes ORDER BY depth,id"
            )
        )
        unmatched = []
        for depth, axis in enumerate(self.request.axes):
            if axis.values is None:
                continue
            seen = set()
            for row in rows:
                if row[2] == depth and row[5]:
                    seen.update(canonical(native(v)) for v in json.loads(row[5])["domain"]["values"])
            missing = [v for v in axis.values if canonical(v) not in seen]
            if missing:
                unmatched.append(
                    {
                        "axis": depth,
                        "kind": axis.kind,
                        "name": axis.name,
                        "unobserved_requested_values": missing,
                    }
                )
        status = "complete" if phase == "complete" and not unmatched else "partial"
        graph = SiteGraph()
        partitions = []
        contexts = []
        mapped = {}
        for key, parent, depth, path, kind, body, hashed, verified, reason, at in rows:
            path = json.loads(path)
            obs = json.loads(body) if body else None
            proof = graph.proof(
                self.request.recipe.url, "tableau_dependent_context", locator=key, content_hash=hashed or ""
            )
            label = (
                "Root selection" if not path else self.request.axes[depth - 1].name + " = " + str(path[-1])
            )
            mapped[key] = graph.node(
                "tableau_context",
                safe_url(self.request.recipe.url),
                key=key,
                label=label,
                state="observed" if obs else "candidate",
                evidence=proof,
                depth=depth,
                status=kind,
                verified=bool(verified),
                domain_count=obs["domain"]["count"] if obs and obs["domain"] else None,
            )
            if parent:
                graph.link(mapped[parent], mapped[key], "selects_dependent_value", proof)
            contexts.append(
                {
                    "id": key,
                    "parent": parent,
                    "depth": depth,
                    "path": path,
                    "status": kind,
                    "verified": bool(verified),
                    "reason": reason,
                    "observed_at": at,
                    "observation": obs,
                    "sha256": hashed,
                }
            )
            if kind == "leaf":
                q = query_for(self.request, path).model_dump()
                q.update(sheet=obs["state"]["sheet"], worksheet=obs["state"]["worksheet"])
                recipe = self.request.recipe.model_dump()
                recipe.update(adapter="tableau", tableau=q, expected_count=None)
                partitions.append(
                    BatchPartition(
                        recipe=CollectionRecipe.model_validate(recipe),
                        selection={a.kind + ":" + a.name: v for a, v in zip(self.request.axes, path)},
                    )
                )
        manifest_path = None
        if partitions and phase != "source_changed":
            manifest = BatchManifest(
                partitions=partitions,
                identity_paths=self.request.identity_paths,
                comparison_paths=self.request.comparison_paths,
                evidence={
                    "kind": "dependent_tableau_domains",
                    "walk_identity": self.get("identity"),
                    "walk_status": status,
                    "phase": phase,
                    "contexts": len(rows),
                    "verified_contexts": sum(r[7] for r in rows),
                    "source_url": safe_url(self.request.recipe.url),
                    "snapshot_consistency": "unverified",
                },
            )
            manifest_path = self.directory / (
                "manifest.json" if status == "complete" else "partial-manifest.json"
            )
            atomic_write(manifest_path, manifest.model_dump_json(indent=2))
        for name in ("manifest.json", "partial-manifest.json"):
            path = self.directory / name
            if path.exists() and path != manifest_path:
                path.unlink()
        outstanding = [
            {"id": r[0], "depth": r[2], "status": r[4], "reason": r[8]}
            for r in rows
            if r[4] in ("pending", "failed") or not r[7]
        ]
        report = {
            "schema_version": 1,
            "url": safe_url(self.request.recipe.url),
            "at": utcnow(),
            "status": status,
            "coverage": {
                "phase": phase,
                "contexts": len(rows),
                "observed_contexts": sum(bool(r[5]) for r in rows),
                "verified_contexts": sum(r[7] for r in rows),
                "leaf_recipes": len(partitions),
                "meaning": "selected ordered axes, relevant domains, replayed prefixes and a second context pass; no row or snapshot completeness claim",
            },
            "graph": graph.export(),
            "api_catalog": [],
            "contexts": contexts,
            "deferred": deferred + outstanding,
            "unmatched_requested_choices": unmatched,
            "metrics": metrics,
            "browser": browser_notes,
            "warnings": [
                "Contexts can be observed at different times; equality does not establish an atomic source snapshot.",
                "Empty domains are deferred because Tableau may return no values for unsupported multi-field filters.",
                "Only requested axes are traversed. Partial manifests cover discovered leaves and remain immutable once used for a batch.",
                "Browser transfer bytes are counted after transfer; local validation/export can exceed the acquisition deadline.",
            ],
        }
        artifacts = write_bundle(report, self.directory)
        artifacts.update(
            database=str(self.directory / "walk.sqlite3"), plan=str(self.directory / "walk-plan.json")
        )
        if self.get("source_change"):
            drift = self.directory / "source-change.json"
            atomic_write(drift, json.dumps(self.get("source_change"), indent=2))
            artifacts["source_change"] = str(drift)
        if manifest_path:
            artifacts["manifest"] = str(manifest_path)
        return {
            "status": status,
            "coverage": report["coverage"],
            "metrics": metrics,
            "unmatched_requested_choices": unmatched,
            "deferred": report["deferred"][:100],
            "deferred_count": len(report["deferred"]),
            "artifacts": artifacts,
        }


async def walk_tableau(request: TableauWalkRequest, directory: Path):
    directory = directory.expanduser().absolute()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    no_symlink(directory / "walk.lock")
    lock = FileLock(directory / "walk.lock", timeout=0)
    try:
        lock.acquire()
    except LockTimeout:
        return {"status": "busy", "reason": "Another process owns this walk"}
    store = None
    started = time.monotonic()
    metrics = {"requests": 0, "response_bytes": 0, "contexts_this_run": 0}
    deferred = []
    notes = []
    try:
        profile = None
        if request.collection.access_profile:
            lease = ProfileLease(request.collection.access_profile, request.collection.profiles_dir)
            try:
                profile = lease.metadata()
            finally:
                lease.close()
        store = WalkStore(directory, request, profile["identity"] if profile else None)
        if store.get("phase") in ("complete", "source_changed"):
            return store.report(metrics, deferred, notes)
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
        while store.get("phase") != "source_changed":
            phase = store.get("phase")
            if phase == "discover":
                candidates = store.db.execute(
                    "SELECT id,depth,path FROM nodes WHERE status='pending' ORDER BY depth,id"
                ).fetchall()
                if (
                    not candidates
                    and not store.db.execute("SELECT 1 FROM nodes WHERE status='failed'").fetchone()
                ):
                    with store.db:
                        store.set("phase", "verify")
                    continue
            else:
                candidates = store.db.execute(
                    "SELECT id,depth,path FROM nodes WHERE verified=0 ORDER BY depth,id"
                ).fetchall()
                if not candidates:
                    with store.db:
                        store.set("phase", "complete")
                    break
            node = next((r for r in candidates if (phase, r[0]) not in attempted), None)
            if node is None:
                break
            remaining_seconds = request.max_seconds - (time.monotonic() - started)
            remaining_requests = request.max_requests - metrics["requests"]
            remaining_bytes = request.max_total_bytes - metrics["response_bytes"]
            if (
                metrics["contexts_this_run"] >= request.max_contexts_per_run
                or remaining_seconds < 0.1
                or remaining_requests < 1
                or remaining_bytes < 1024
            ):
                deferred.append({"reason": "walk_context_request_byte_or_time_budget"})
                break
            gate = access.gate(request.recipe.url)
            if gate:
                deferred.append({"reason": "access:" + gate})
                break
            key, depth, raw_path = node
            path = json.loads(raw_path)
            attempted.add((phase, key))
            metrics["contexts_this_run"] += 1
            options = request.collection
            policy = DiscoveryRequest(
                url=request.recipe.url,
                access_profile=options.access_profile,
                profiles_dir=options.profiles_dir,
                allowed_hosts=options.allowed_hosts,
                allow_private=options.allow_private,
                respect_robots=options.respect_robots,
                max_requests=min(5000, options.max_requests, remaining_requests),
                max_total_bytes=min(200_000_000, options.max_total_bytes, remaining_bytes),
                max_response_bytes=options.max_response_bytes,
                delay=options.delay,
                timeout=options.timeout,
                browser=options.browser,
                probe_apis=False,
            )
            discovery = Discovery(policy)
            discovery.transport.access.states.update(access.states)
            browser = TableauBrowser(
                discovery,
                timeout=options.timeout,
                mode=options.browser,
                binding=request.recipe.access_binding,
            )
            try:
                context_seconds = min(remaining_seconds, request.context_seconds, options.max_seconds)
                async with asyncio.timeout(context_seconds):
                    async with browser:
                        observations = await browser.call(
                            "context_path",
                            timeout_seconds=context_seconds,
                            queries=[query_for(request, path[:i]).model_dump() for i in range(depth + 1)],
                            axes=[a.model_dump() for a in request.axes],
                            resetFilters=[a.name for a in request.axes if a.kind == "filter"],
                            maxValues=request.max_domain_values,
                        )
                store.commit((key, depth, path), observations, verification=phase == "verify")
            except TableauApiError as exc:
                with store.db:
                    store.db.execute(
                        "UPDATE nodes SET status=?,reason=? WHERE id=?",
                        ("pending" if exc.limit or exc.permission else "failed", str(exc), key),
                    ) if phase == "discover" else store.db.execute(
                        "UPDATE nodes SET reason=? WHERE id=?", (str(exc), key)
                    )
                deferred.append({"id": key, "reason": str(exc)})
            except TimeoutError:
                with store.db:
                    store.db.execute("UPDATE nodes SET reason=? WHERE id=?", ("context_time_budget", key))
                deferred.append({"id": key, "reason": "context_time_budget"})
            except ValueError as exc:
                if store.get("phase") != "source_changed" and phase == "discover":
                    with store.db:
                        store.db.execute(
                            "UPDATE nodes SET status=?,reason=? WHERE id=?", ("failed", str(exc), key)
                        )
                deferred.append({"id": key, "reason": str(exc)})
                if phase == "verify":
                    break
            finally:
                await discovery.transport.close()
                stats = discovery.transport.stats()
                metrics["requests"] += stats["requests"]
                metrics["response_bytes"] += stats["response_bytes"]
                access.states.update(stats["access"]["origin_states"])
                with store.db:
                    store.set("access", access.states)
                if len(notes) < 20:
                    notes.append(browser.evidence())
        return store.report(metrics, deferred, notes)
    finally:
        if store:
            store.db.close()
        lock.release()
