"""Durable multi-selection acquisition; child jobs retain their own evidence."""

import hashlib
import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path

from filelock import FileLock, Timeout as LockTimeout

from .access import AccessController, REPAIR
from .artifacts import atomic_write
from .batch_spec import BatchRequest, digest
from .harvest import HarvestRequest, harvest
from .metadata_store import MetadataStore
from .models import utcnow
from .recipes import MISSING, canonical, pointer, recipe_identity
from .sessions import ProfileLease
from .urls import clean


def no_symlink(path):
    if path.is_symlink():
        raise ValueError("Batch artifacts and child directories cannot be symbolic links")


def read_state(directory, recipe, access_identity):
    no_symlink(directory)
    path = directory / "job.sqlite3"
    no_symlink(path)
    if not path.exists():
        return None
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
        value = db.execute("SELECT value FROM meta WHERE key=?", ("state",)).fetchone()
    if not value:
        raise ValueError("Child job has no committed state")
    state = json.loads(value[0])
    if (
        state["recipe_hash"] != digest(recipe_identity(recipe))
        or state.get("access_identity") != access_identity
    ):
        raise ValueError("Child recipe or access identity disagrees with batch")
    return state


def fingerprints(row, manifest, tableau):
    identity = None
    if manifest.identity_paths:
        values = [pointer(row, p) for p in manifest.identity_paths]
        if all(v is not MISSING and v is not None and (not isinstance(v, str) or v.strip()) for v in values):
            identity = digest(canonical(values))
    if manifest.comparison_paths:
        values = [pointer(row, p) for p in manifest.comparison_paths]
        payload = [{"present": False} if v is MISSING else {"present": True, "value": v} for v in values]
    else:
        payload = row["values"] if tableau else row
    return identity, digest(canonical(payload))


class BatchStore(MetadataStore):
    def __init__(self, directory, manifest, binding):
        self.directory, self.manifest = directory, manifest
        path = directory / "batch.sqlite3"
        existing = path.exists()
        for name in (
            "batch.sqlite3",
            "batch.sqlite3-wal",
            "batch.sqlite3-shm",
            "manifest.json",
            "partition-catalog.json",
            "batch.json",
            "records.jsonl",
            "jobs",
        ):
            no_symlink(directory / name)
        if not existing and any(p.name != "batch.lock" for p in directory.iterdir()):
            raise ValueError("Choose an empty batch directory")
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
                raise ValueError("Existing batch database is not recognized")
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA cache_size=-4096")
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS partitions(
                  id TEXT PRIMARY KEY,ordinal INTEGER UNIQUE NOT NULL,status TEXT NOT NULL,
                  result TEXT,records INTEGER NOT NULL DEFAULT 0,dataset_hash TEXT,index_hash TEXT);
                CREATE TABLE IF NOT EXISTS observations(
                  partition_id TEXT NOT NULL REFERENCES partitions(id),ordinal INTEGER NOT NULL,
                  body_hash TEXT NOT NULL,identity_key TEXT,payload_hash TEXT NOT NULL,
                  PRIMARY KEY(partition_id,ordinal));
                CREATE INDEX IF NOT EXISTS observations_identity ON observations(identity_key,partition_id,payload_hash);
                CREATE INDEX IF NOT EXISTS observations_payload ON observations(payload_hash,partition_id);
            """)
            identity = digest(canonical([manifest.model_dump(), binding]))
            saved = self.get("identity")
            if existing and not saved:
                raise ValueError("Batch has no committed identity")
            if saved and saved != identity:
                raise ValueError("Batch manifest or access identity changed; choose a new directory")
            if not saved:
                with self.db:
                    self.set("identity", identity)
                    self.set("access", {})
                    self.db.executemany(
                        "INSERT INTO partitions(id,ordinal,status) VALUES (?,?,?)",
                        [(p.id, i, "pending") for i, p in enumerate(manifest.partitions)],
                    )
                atomic_write(directory / "manifest.json", manifest.model_dump_json(indent=2))
            if self.db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("Batch SQLite integrity check failed")
            if self.db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Batch observation has no matching partition")
            manifest_path = directory / "manifest.json"
            if not manifest_path.exists():
                atomic_write(manifest_path, manifest.model_dump_json(indent=2))
            elif json.loads(manifest_path.read_text()) != manifest.model_dump():
                raise ValueError("Saved batch manifest artifact changed")
            catalog = [
                {"id": p.id, "ordinal": i, "selection": p.selection}
                for i, p in enumerate(manifest.partitions)
            ]
            catalog_path = directory / "partition-catalog.json"
            if not catalog_path.exists():
                atomic_write(catalog_path, json.dumps(catalog, indent=2))
            elif json.loads(catalog_path.read_text()) != catalog:
                raise ValueError("Saved batch partition catalog changed")
            expected = [(p.id, i) for i, p in enumerate(manifest.partitions)]
            if self.db.execute("SELECT id,ordinal FROM partitions ORDER BY ordinal").fetchall() != expected:
                raise ValueError("Batch partition inventory changed")
        except BaseException:
            self.db.close()
            raise

    def save_result(self, part, result):
        compact = {
            k: result.get(k)
            for k in (
                "status",
                "reason",
                "records",
                "pages",
                "coverage",
                "snapshot_consistency",
                "retry_after_at",
            )
        }
        compact["report"] = str(self.directory / "jobs" / part.id / "job.json")
        with self.db:
            self.db.execute(
                "UPDATE partitions SET status=?,result=? WHERE id=?",
                (result["status"], canonical(clean(compact)), part.id),
            )

    def rows(self, part):
        path = self.directory / "jobs" / part.id / "records.jsonl"
        no_symlink(path)
        with path.open("rb") as stream:
            ordinal = 0
            while True:
                line = stream.readline(50_000_001)
                if not line:
                    break
                if len(line) > 50_000_000 or not line.endswith(b"\n"):
                    raise ValueError("Invalid or oversized child JSONL record")
                ordinal += 1
                yield ordinal, line, json.loads(line)

    def ingest(self, part, result):
        """No network work in this transaction; a killed import rolls back and reuses the child."""
        previous = self.db.execute(
            "SELECT dataset_hash,index_hash,records FROM partitions WHERE id=?", (part.id,)
        ).fetchone()
        expected = result["artifacts"]["dataset"]
        if previous[0] and (previous[0] != expected["sha256"] or previous[2] != result["records"]):
            raise ValueError("Completed child dataset changed")
        tableau = result.get("adapter", {}).get("name") == "tableau"
        data_hash, index_hash, count, size = hashlib.sha256(), hashlib.sha256(), 0, 0
        with self.db:
            for ordinal, line, row in self.rows(part):
                identity, payload = fingerprints(row, self.manifest, tableau)
                body_hash = digest(canonical(row))
                observation = (body_hash, identity, payload)
                data_hash.update(line)
                index_hash.update(canonical([ordinal, *observation]).encode())
                count, size = ordinal, size + len(line)
                if previous[0]:
                    stored = self.db.execute(
                        "SELECT body_hash,identity_key,payload_hash FROM observations WHERE partition_id=? AND ordinal=?",
                        (part.id, ordinal),
                    ).fetchone()
                    if stored != observation:
                        raise ValueError("Batch observation index disagrees with child data")
                else:
                    self.db.execute(
                        "INSERT INTO observations VALUES (?,?,?,?,?)", (part.id, ordinal, *observation)
                    )
            if (
                count != result["records"]
                or count != expected["rows"]
                or size != expected["bytes"]
                or data_hash.hexdigest() != expected["sha256"]
            ):
                raise ValueError("Child JSONL differs from verified collection report")
            if previous[1] and previous[1] != index_hash.hexdigest():
                raise ValueError("Batch observation digest changed")
            if (
                self.db.execute(
                    "SELECT count(*) FROM observations WHERE partition_id=?", (part.id,)
                ).fetchone()[0]
                != count
            ):
                raise ValueError("Batch observation count differs from child")
            self.db.execute(
                "UPDATE partitions SET records=?,dataset_hash=?,index_hash=? WHERE id=?",
                (count, data_hash.hexdigest(), index_hash.hexdigest(), part.id),
            )

    def overlaps(self):
        def scalar(sql):
            return self.db.execute(sql).fetchone()[0]

        return {
            "rows": scalar("SELECT count(*) FROM observations"),
            "distinct_content_fingerprints": scalar("SELECT count(DISTINCT payload_hash) FROM observations"),
            "cross_partition_content_groups": scalar(
                "SELECT count(*) FROM (SELECT payload_hash FROM observations GROUP BY payload_hash HAVING count(DISTINCT partition_id)>1)"
            ),
            "identity_configured": bool(self.manifest.identity_paths),
            "distinct_identities": scalar("SELECT count(DISTINCT identity_key) FROM observations")
            if self.manifest.identity_paths
            else None,
            "missing_identity_rows": scalar("SELECT count(*) FROM observations WHERE identity_key IS NULL")
            if self.manifest.identity_paths
            else None,
            "cross_partition_identity_groups": scalar(
                "SELECT count(*) FROM (SELECT identity_key FROM observations WHERE identity_key IS NOT NULL GROUP BY identity_key HAVING count(DISTINCT partition_id)>1)"
            )
            if self.manifest.identity_paths
            else None,
            "conflicting_identity_groups": scalar(
                "SELECT count(*) FROM (SELECT identity_key FROM observations WHERE identity_key IS NOT NULL GROUP BY identity_key HAVING count(DISTINCT payload_hash)>1)"
            )
            if self.manifest.identity_paths
            else None,
            "within_partition_duplicate_identity_groups": scalar(
                "SELECT count(*) FROM (SELECT partition_id,identity_key FROM observations WHERE identity_key IS NOT NULL GROUP BY partition_id,identity_key HAVING count(*)>1)"
            )
            if self.manifest.identity_paths
            else None,
            "deduplication": "none; all rows and partition provenance preserved",
        }

    def export(self, maximum):
        fd, temp = tempfile.mkstemp(prefix=".export-", dir=self.directory)
        hashed, count, size, truncated = hashlib.sha256(), 0, 0, False
        try:
            with os.fdopen(fd, "wb") as stream:
                for part in self.manifest.partitions:
                    saved = self.db.execute(
                        "SELECT dataset_hash,records FROM partitions WHERE id=?", (part.id,)
                    ).fetchone()
                    if not saved[0]:
                        continue
                    data_hash, child_count = hashlib.sha256(), 0
                    for ordinal, line, row in self.rows(part):
                        data_hash.update(line)
                        child_count = ordinal
                        expected = self.db.execute(
                            "SELECT body_hash FROM observations WHERE partition_id=? AND ordinal=?",
                            (part.id, ordinal),
                        ).fetchone()
                        if not expected or expected[0] != digest(canonical(row)):
                            raise ValueError("Child changed during batch export")
                        chunk = (
                            canonical({"_batch": {"partition": part.id, "row": ordinal}, "record": row})
                            + "\n"
                        ).encode()
                        if truncated or size + len(chunk) > maximum:
                            truncated = True
                            continue
                        stream.write(chunk)
                        hashed.update(chunk)
                        count, size = count + 1, size + len(chunk)
                    if child_count != saved[1] or data_hash.hexdigest() != saved[0]:
                        raise ValueError("Child dataset changed during batch export")
                stream.flush()
                os.fsync(stream.fileno())
            path = self.directory / "records.jsonl"
            os.replace(temp, path)
            return {
                "path": str(path),
                "rows": count,
                "bytes": size,
                "sha256": hashed.hexdigest(),
                "truncated": truncated,
            }
        finally:
            if os.path.exists(temp):
                os.unlink(temp)


async def harvest_batch(request: BatchRequest, directory: Path):
    directory = directory.expanduser().absolute()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    no_symlink(directory / "batch.lock")
    lock = FileLock(directory / "batch.lock", timeout=0)
    try:
        lock.acquire()
    except LockTimeout:
        return {"status": "busy", "reason": "Another process owns this batch"}
    store = None
    started = time.monotonic()
    try:
        profile = None
        if request.collection.access_profile:
            lease = ProfileLease(
                request.collection.access_profile, request.collection.profiles_dir, allow_expired=True
            )
            try:
                profile = lease.metadata()
            finally:
                lease.close()
        access_identity = profile["identity"] if profile else None
        store = BatchStore(directory, request.manifest, {"access_identity": access_identity})
        access = AccessController(store.get("access", {}))
        revision = profile["revision"] if profile else None
        expired = bool(profile and profile["status"] == "expired")
        scoped = bool(profile and profile.get("credential_policy") == "scoped")
        if (
            not expired
            and not scoped
            and (request.collection.retry_failed or store.get("profile_revision") != revision)
        ):
            access.states = {
                host: {k: v for k, v in state.items() if k == "retry_at" or k == "kind" and v not in REPAIR}
                for host, state in access.states.items()
            }
        metrics = {"requests": 0, "response_bytes": 0, "partitions_attempted": 0}
        deferred, uncertain_usage = [], False
        states = {}
        for part in request.manifest.partitions:
            states[part.id] = read_state(directory / "jobs" / part.id, part.recipe, access_identity)
        with store.db:
            store.set("profile_revision", revision)
            store.set("access", access.states)
        for part in request.manifest.partitions:
            state = states[part.id] or {}
            local = state.get("status") in ("complete", "incomplete") or (
                state.get("status") == "failed" and not request.collection.retry_failed
            )
            remaining_seconds = request.max_seconds - (time.monotonic() - started)
            remaining_requests = request.max_requests - metrics["requests"]
            remaining_bytes = request.max_total_bytes - metrics["response_bytes"]
            total_rows = sum(s.get("row_count", 0) for s in states.values() if s)
            total_output = sum(s.get("records_bytes", 0) for s in states.values() if s)
            row_allowance = request.max_records - total_rows + state.get("row_count", 0)
            output_allowance = request.max_output_bytes - total_output + state.get("records_bytes", 0)
            if not local:
                if expired and request.collection.session_repair is None:
                    deferred.append({"partition": part.id, "reason": "access:profile_expired"})
                    continue
                if uncertain_usage:
                    deferred.append({"partition": part.id, "reason": "previous_child_usage_unavailable"})
                    continue
                gate = access.gate(part.recipe.url)
                if gate:
                    deferred.append({"partition": part.id, "reason": "access:" + gate})
                    continue
                if metrics["partitions_attempted"] >= request.max_partitions_per_run:
                    reason = "partition_attempt_budget"
                elif remaining_requests < 1 or remaining_bytes < 1024 or remaining_seconds < 0.1:
                    reason = "batch_request_byte_or_time_budget"
                elif row_allowance < 1 or output_allowance < 1:
                    reason = "batch_record_or_output_budget"
                else:
                    reason = ""
                if reason:
                    deferred.append({"partition": part.id, "reason": reason})
                    continue
            options = request.collection.model_dump()
            if not local:
                options.update(
                    max_requests=min(options["max_requests"], remaining_requests),
                    max_total_bytes=min(options["max_total_bytes"], remaining_bytes),
                    max_seconds=min(options["max_seconds"], remaining_seconds),
                    max_records=min(options["max_records"], row_allowance),
                    max_output_bytes=min(options["max_output_bytes"], output_allowance),
                )
                metrics["partitions_attempted"] += 1
            child = directory / "jobs" / part.id
            try:
                result = await harvest(HarvestRequest(recipe=part.recipe, **options), child)
            except (ValueError, OSError, sqlite3.Error) as exc:
                # Error text can contain data or credentials from third-party libraries.
                deferred.append(
                    {"partition": part.id, "reason": "child_setup_or_integrity:" + type(exc).__name__}
                )
                uncertain_usage = True
                continue
            metrics["requests"] += result.get("metrics", {}).get("requests", 0)
            metrics["response_bytes"] += result.get("metrics", {}).get("response_bytes", 0)
            access.states.update(result.get("metrics", {}).get("access", {}).get("origin_states", {}))
            with store.db:
                store.set("access", access.states)
            if result["status"] == "busy":
                deferred.append({"partition": part.id, "reason": "child_busy"})
                continue
            states[part.id] = read_state(child, part.recipe, access_identity)
            store.save_result(part, result)
            if result["status"] == "complete":
                child_lock = FileLock(child / "job.lock", timeout=0)
                try:
                    with child_lock:
                        store.ingest(part, result)
                except LockTimeout:
                    deferred.append({"partition": part.id, "reason": "child_busy_during_index"})
            else:
                deferred.append({"partition": part.id, "reason": result.get("reason") or result["status"]})
        dataset = store.export(request.max_output_bytes)
        if dataset["truncated"]:
            deferred.append({"reason": "combined_output_byte_budget"})
        partitions = []
        for pid, number, status, result, count, checksum in store.db.execute(
            "SELECT id,ordinal,status,result,records,dataset_hash FROM partitions ORDER BY ordinal"
        ):
            item = json.loads(result) if result else {}
            partitions.append(
                {
                    **item,
                    "id": pid,
                    "ordinal": number,
                    "status": status,
                    "indexed_records": count,
                    "indexed": checksum is not None,
                }
            )
        complete = sum(p["status"] == "complete" and p["indexed"] for p in partitions)
        report = {
            "schema_version": 1,
            "at": utcnow(),
            "status": "complete" if not deferred and complete == len(partitions) else "partial",
            "coverage": "selected_partition_jobs_complete"
            if not deferred and complete == len(partitions)
            else "partial",
            "snapshot_consistency": "unverified",
            "planned_partitions": len(partitions),
            "completed_partitions": complete,
            "harvested_records": sum(s.get("row_count", 0) for s in states.values() if s),
            "overlap": store.overlaps(),
            "partitions": partitions,
            "deferred": deferred,
            "metrics": metrics,
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "artifacts": {
                "dataset": dataset,
                "manifest": str(directory / "manifest.json"),
                "partition_catalog": str(directory / "partition-catalog.json"),
                "database": str(directory / "batch.sqlite3"),
                "report": str(directory / "batch.json"),
            },
            "limitations": [
                "Only selected manifest partitions are scheduled; dependent combinations may be invalid or empty.",
                "Child completion evidence is preserved individually; complete does not prove a whole-source or atomic snapshot.",
                "All rows are retained. Content equality and caller-supplied identity paths are not independent business identity.",
                "Budgets bound acquisition per invocation and cumulative child record bytes; hashing, indexing, export, and browser transfer completion can exceed the time/transfer budget. Disk use also includes child databases, indexes and artifacts.",
            ],
        }
        atomic_write(directory / "batch.json", json.dumps(clean(report), indent=2))
        return {k: v for k, v in report.items() if k not in ("partitions", "deferred")} | {
            "deferred": deferred[:100],
            "deferred_count": len(deferred),
            "deferred_preview_is_complete": len(deferred) <= 100,
            "partition_preview": partitions[:20],
            "partition_preview_is_complete": len(partitions) <= 20,
        }
    finally:
        if store:
            store.db.close()
        lock.release()
