"""Durable, exact occurrence and identity reconciliation of frozen dataset artifacts."""

import hashlib
import json
import os
import sqlite3
import tempfile
import time
from contextlib import ExitStack
from itertools import groupby
from pathlib import Path
from typing import Literal

from filelock import FileLock, Timeout as LockTimeout
from pydantic import Field, model_validator

from .artifacts import atomic_write
from .batch import no_symlink
from .batch_spec import digest
from .dataset_source import DatasetInput, DatasetSource, valid_pointer
from .metadata_store import MetadataStore
from .models import Model, utcnow
from .recipes import MISSING, canonical, pointer

EMPTY = hashlib.sha256(b"").hexdigest()
DETAILS = ("occurrence-differences.jsonl", "identity-differences.jsonl", "field-differences.jsonl")


class ReconcileRequest(Model):
    reference: DatasetInput
    candidate: DatasetInput
    identity_paths: list[str] = Field(default_factory=list, max_length=20)
    relation: Literal["equal", "contains_reference"] = "equal"
    require_complete_sources: bool = True
    require_unique_identities: bool = False
    max_input_bytes: int = Field(default=20 * 1024**3, ge=1, le=10 * 1024**4)
    max_record_bytes: int = Field(default=2_000_000, ge=64, le=20_000_000)
    max_projected_bytes: int = Field(default=20 * 1024**3, ge=1, le=10 * 1024**4)
    max_rows_per_run: int = Field(default=1_000_000, ge=1, le=1_000_000_000)
    max_index_seconds: float = Field(default=600, ge=0.01, le=86400)
    max_validation_seconds: float = Field(default=600, ge=0.01, le=86400)
    max_output_bytes: int = Field(default=1024**3, ge=1, le=10 * 1024**4)

    @model_validator(mode="after")
    def validate_contract(self):
        for path in self.identity_paths:
            valid_pointer(path)
        if len(set(self.identity_paths)) != len(self.identity_paths):
            raise ValueError("Identity pointers must be unique")
        if self.require_unique_identities and not self.identity_paths:
            raise ValueError("Unique-identity acceptance requires identity_paths")
        return self

    def identity(self):
        return {
            k: self.model_dump()[k]
            for k in (
                "reference",
                "candidate",
                "identity_paths",
                "relation",
                "require_complete_sources",
                "require_unique_identities",
            )
        }


def identity(body, paths):
    if not paths:
        return None
    row = json.loads(body)
    values = [pointer(row, p) for p in paths]
    if any(type(v) not in (str, int, float, bool) or isinstance(v, str) and not v.strip() for v in values):
        return None
    value = canonical(values)
    return value if len(value.encode()) <= 16_000 else None


def entry_hash(side, ordinal, payload, key, provenance, length):
    return digest(canonical([side, ordinal, payload, key, provenance, length]))


class ReconcileStore(MetadataStore):
    def __init__(self, directory, request):
        self.directory, self.request = directory, request
        for name in (
            "reconcile.sqlite3",
            "reconcile.sqlite3-wal",
            "reconcile.sqlite3-shm",
            "reconcile-plan.json",
            "reconciliation.json",
            "source-change.json",
            *DETAILS,
        ):
            no_symlink(directory / name)
        path = directory / "reconcile.sqlite3"
        existing = path.exists()
        if not existing and any(p.name != "reconcile.lock" for p in directory.iterdir()):
            raise ValueError("Choose an empty reconciliation directory")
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
                raise ValueError("Unrecognized reconciliation checkpoint")
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA cache_size=-4096")
            self.db.execute("PRAGMA temp_store=FILE")
            self.db.executescript("""
              CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS inputs(side INTEGER PRIMARY KEY,rows INTEGER NOT NULL DEFAULT 0,
                complete INTEGER NOT NULL DEFAULT 0,chain TEXT NOT NULL,bytes INTEGER NOT NULL DEFAULT 0);
              CREATE TABLE IF NOT EXISTS payloads(hash TEXT PRIMARY KEY,body TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS identities(hash TEXT PRIMARY KEY,body TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS records(side INTEGER NOT NULL REFERENCES inputs(side),ordinal INTEGER NOT NULL,
                payload TEXT NOT NULL REFERENCES payloads(hash),identity_key TEXT REFERENCES identities(hash),
                provenance TEXT NOT NULL,row_hash TEXT NOT NULL,bytes INTEGER NOT NULL,
                PRIMARY KEY(side,ordinal));
              CREATE INDEX IF NOT EXISTS records_payload ON records(side,payload);
              CREATE INDEX IF NOT EXISTS records_identity ON records(side,identity_key,payload);
            """)
            saved = self.get("identity")
            expected = digest(canonical(request.identity()))
            if existing and not saved or saved and saved != expected:
                raise ValueError(
                    "Reconciliation contract changed or was not committed; choose a new directory"
                )
            if not saved:
                with self.db:
                    self.set("identity", expected)
                    self.set("phase", "index")
                    self.db.executemany(
                        "INSERT INTO inputs(side,chain) VALUES (?,?)", [(0, EMPTY), (1, EMPTY)]
                    )
            plan = directory / "reconcile-plan.json"
            if plan.exists() and json.loads(plan.read_text()) != request.identity():
                raise ValueError("Saved reconciliation plan changed")
            atomic_write(plan, json.dumps(request.identity(), indent=2))
            self.validate()
        except BaseException:
            self.db.close()
            raise

    def bind(self, snapshots):
        previous = self.get("sources")
        if previous and previous != snapshots:
            with self.db:
                self.set("phase", "source_changed")
                self.set("source_change", {"expected": previous, "observed": snapshots, "at": utcnow()})
        elif not previous:
            with self.db:
                self.set("sources", snapshots)

    def validate(self):
        if (
            self.db.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
            or self.db.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ValueError("Reconciliation database integrity failed")
        if self.db.execute("SELECT side FROM inputs ORDER BY side").fetchall() != [(0,), (1,)]:
            raise ValueError("Reconciliation input inventory corrupt")
        for table in ("payloads", "identities"):
            for hashed, body, size in self.db.execute(
                f"SELECT hash,substr(body,1,?),length(CAST(body AS BLOB)) FROM {table}",
                (self.request.max_record_bytes + 1,),
            ):
                if size > self.request.max_record_bytes or digest(body) != hashed:
                    raise ValueError("Reconciliation stored value hash mismatch")
        for side, count, complete, chain, size in self.db.execute(
            "SELECT side,rows,complete,chain,bytes FROM inputs ORDER BY side"
        ):
            seen, used, actual = 0, 0, EMPTY
            for ordinal, payload, key, prov, hashed, length in self.db.execute(
                "SELECT ordinal,payload,identity_key,provenance,row_hash,bytes FROM records WHERE side=? ORDER BY ordinal",
                (side,),
            ):
                seen += 1
                if (
                    ordinal != seen
                    or entry_hash(side, ordinal, payload, key, json.loads(prov), length) != hashed
                    or length < 0
                ):
                    raise ValueError("Reconciliation occurrence checkpoint corrupt")
                used += length
                actual = digest(actual + hashed)
            if (count, chain, size) != (seen, actual, used) or complete not in (0, 1):
                raise ValueError("Reconciliation cursor/digest checkpoint corrupt")
            if complete and self.get("sources") and count != self.get("sources")[side]["rows"]:
                raise ValueError("Completed reconciliation input has the wrong row count")
        if self.get("phase") not in ("index", "indexed", "source_changed"):
            raise ValueError("Reconciliation phase corrupt")
        if (
            self.get("phase") == "indexed"
            and self.db.execute("SELECT count(*) FROM inputs WHERE complete=1").fetchone()[0] != 2
        ):
            raise ValueError("Reconciliation phase disagrees with unfinished inputs")

    def append(self, side, rows):
        if not rows:
            return
        old, chain, size = self.db.execute(
            "SELECT rows,chain,bytes FROM inputs WHERE side=?", (side,)
        ).fetchone()
        payloads, identities, stored = {}, {}, []
        for ordinal, body, key_body, prov in rows:
            old += 1
            if ordinal != old:
                raise ValueError("Reconciliation append is not contiguous")
            payload = digest(body)
            key = digest(key_body) if key_body is not None else None
            payloads[payload] = body
            if key_body is not None:
                identities[key] = key_body
            length = len(body.encode())
            hashed = entry_hash(side, ordinal, payload, key, prov, length)
            chain = digest(chain + hashed)
            size += length
            stored.append((side, ordinal, payload, key, canonical(prov), hashed, length))
        with self.db:
            for table, values in (("payloads", payloads), ("identities", identities)):
                keys = list(values)
                for start in range(0, len(keys), 500):
                    chunk = keys[start : start + 500]
                    marks = ",".join("?" for _ in chunk)
                    for hashed, body in self.db.execute(
                        f"SELECT hash,body FROM {table} WHERE hash IN ({marks})", chunk
                    ):
                        if values[hashed] != body:
                            raise ValueError("Reconciliation hash collision or corrupt stored value")
                self.db.executemany(f"INSERT OR IGNORE INTO {table}(hash,body) VALUES (?,?)", values.items())
            self.db.executemany("INSERT INTO records VALUES (?,?,?,?,?,?,?)", stored)
            self.db.execute("UPDATE inputs SET rows=?,chain=?,bytes=? WHERE side=?", (old, chain, size, side))

    def summary(self):
        self.db.executescript("""
          DROP TABLE IF EXISTS temp.counts;
          CREATE TEMP TABLE counts AS SELECT side,payload,count(*) n FROM records GROUP BY side,payload;
          CREATE UNIQUE INDEX temp.counts_key ON counts(side,payload);
          DROP TABLE IF EXISTS temp.idcounts;
          CREATE TEMP TABLE idcounts AS SELECT side,identity_key,count(*) n,count(DISTINCT payload) variants
            FROM records WHERE identity_key IS NOT NULL GROUP BY side,identity_key;
          CREATE UNIQUE INDEX temp.idcounts_key ON idcounts(side,identity_key);
          DROP TABLE IF EXISTS temp.variants;
          CREATE TEMP TABLE variants AS SELECT side,identity_key,payload,count(*) n FROM records
            WHERE identity_key IS NOT NULL GROUP BY side,identity_key,payload;
          CREATE UNIQUE INDEX temp.variants_key ON variants(side,identity_key,payload);
          DROP TABLE IF EXISTS temp.variant_keys;
          CREATE TEMP TABLE variant_keys AS SELECT DISTINCT identity_key,payload FROM variants;
          CREATE UNIQUE INDEX temp.variant_keys_key ON variant_keys(identity_key,payload);
          DROP TABLE IF EXISTS temp.samples;
          CREATE TEMP TABLE samples AS SELECT side,payload,ordinal,provenance FROM (
            SELECT side,payload,ordinal,provenance,row_number() OVER(PARTITION BY side,payload ORDER BY ordinal) n FROM records) WHERE n<=5;
          CREATE INDEX temp.samples_key ON samples(payload,side,ordinal);
        """)

        def scalar(sql, args=()):
            return self.db.execute(sql, args).fetchone()[0]

        counts = self.db.execute("SELECT side,rows FROM inputs ORDER BY side").fetchall()
        matched = scalar(
            "SELECT coalesce(sum(min(a.n,b.n)),0) FROM counts a JOIN counts b ON b.side=1 AND b.payload=a.payload WHERE a.side=0"
        )
        summary = {
            "reference_rows": counts[0][1],
            "candidate_rows": counts[1][1],
            "matching_occurrences": matched,
            "reference_only_occurrences": counts[0][1] - matched,
            "candidate_only_occurrences": counts[1][1] - matched,
        }
        if self.request.identity_paths:
            summary["identities"] = {
                "reference": scalar("SELECT count(*) FROM idcounts WHERE side=0"),
                "candidate": scalar("SELECT count(*) FROM idcounts WHERE side=1"),
                "shared": scalar(
                    "SELECT count(*) FROM idcounts a JOIN idcounts b ON b.side=1 AND b.identity_key=a.identity_key WHERE a.side=0"
                ),
                "missing_reference_rows": scalar(
                    "SELECT count(*) FROM records WHERE side=0 AND identity_key IS NULL"
                ),
                "missing_candidate_rows": scalar(
                    "SELECT count(*) FROM records WHERE side=1 AND identity_key IS NULL"
                ),
                "duplicate_reference_groups": scalar("SELECT count(*) FROM idcounts WHERE side=0 AND n>1"),
                "duplicate_candidate_groups": scalar("SELECT count(*) FROM idcounts WHERE side=1 AND n>1"),
                "conflicting_reference_groups": scalar(
                    "SELECT count(*) FROM idcounts WHERE side=0 AND variants>1"
                ),
                "conflicting_candidate_groups": scalar(
                    "SELECT count(*) FROM idcounts WHERE side=1 AND variants>1"
                ),
            }
            ids = summary["identities"]
            ids["reference_only"] = ids["reference"] - ids["shared"]
            ids["candidate_only"] = ids["candidate"] - ids["shared"]
            ids["shared_with_different_occurrences"] = scalar("""SELECT count(*) FROM (
              SELECT a.identity_key FROM variants a LEFT JOIN variants b ON b.side=1 AND b.identity_key=a.identity_key AND b.payload=a.payload
                JOIN idcounts i ON i.side=1 AND i.identity_key=a.identity_key WHERE a.side=0 AND a.n!=coalesce(b.n,0)
              UNION SELECT b.identity_key FROM variants b LEFT JOIN variants a ON a.side=0 AND a.identity_key=b.identity_key AND a.payload=b.payload
                JOIN idcounts i ON i.side=0 AND i.identity_key=b.identity_key WHERE b.side=1 AND b.n!=coalesce(a.n,0))""")
        return summary

    def occurrence_differences(self):
        rows = self.db.execute("""SELECT p.hash,p.body,coalesce(a.n,0),coalesce(b.n,0),s.side,s.provenance FROM payloads p
            LEFT JOIN counts a ON a.side=0 AND a.payload=p.hash LEFT JOIN counts b ON b.side=1 AND b.payload=p.hash
            JOIN samples s ON s.payload=p.hash
            WHERE coalesce(a.n,0)!=coalesce(b.n,0) ORDER BY p.hash,s.side,s.ordinal""")
        for hashed, group in groupby(rows, key=lambda r: r[0]):
            locations = {"reference": [], "candidate": []}
            for _, body, a, b, side, prov in group:
                locations["reference" if side == 0 else "candidate"].append(json.loads(prov))
            yield {
                "payload_sha256": hashed,
                "reference_occurrences": a,
                "candidate_occurrences": b,
                "reference_only": max(0, a - b),
                "candidate_only": max(0, b - a),
                "record": json.loads(body),
                "location_samples": locations,
                "location_samples_are_complete": a <= 5 and b <= 5,
            }

    def identity_differences(self):
        rows = self.db.execute("""SELECT i.body,coalesce(c.n,0),coalesce(d.n,0),coalesce(c.variants,0),coalesce(d.variants,0),p.hash,p.body,coalesce(a.n,0),coalesce(b.n,0)
          FROM variant_keys k JOIN identities i ON i.hash=k.identity_key JOIN payloads p ON p.hash=k.payload
          LEFT JOIN idcounts c ON c.side=0 AND c.identity_key=k.identity_key LEFT JOIN idcounts d ON d.side=1 AND d.identity_key=k.identity_key
          LEFT JOIN variants a ON a.side=0 AND a.identity_key=k.identity_key AND a.payload=k.payload
          LEFT JOIN variants b ON b.side=1 AND b.identity_key=k.identity_key AND b.payload=k.payload
          WHERE coalesce(a.n,0)!=coalesce(b.n,0) OR c.n>1 OR d.n>1 ORDER BY k.identity_key,k.payload""")
        for value, a, b, va, vb, hashed, body, na, nb in rows:
            yield {
                "identity": json.loads(value),
                "reference_rows": a,
                "candidate_rows": b,
                "reference_variants": va,
                "candidate_variants": vb,
                "payload_sha256": hashed,
                "record": json.loads(body),
                "reference_occurrences": na,
                "candidate_occurrences": nb,
                "pairing": "variant counts; no arbitrary pairing of duplicate identities",
            }

    def field_differences(self):
        rows = self.db.execute("""SELECT i.body,p.body,q.body FROM idcounts a JOIN idcounts b ON b.side=1 AND b.identity_key=a.identity_key
          JOIN identities i ON i.hash=a.identity_key JOIN records r ON r.side=0 AND r.identity_key=a.identity_key
          JOIN records s ON s.side=1 AND s.identity_key=a.identity_key JOIN payloads p ON p.hash=r.payload JOIN payloads q ON q.hash=s.payload
          WHERE a.side=0 AND a.n=1 AND b.n=1 AND r.payload!=s.payload ORDER BY i.hash""")
        for value, a, b in rows:
            for path, left, right in diff_fields(json.loads(a), json.loads(b)):
                yield {
                    "identity": json.loads(value),
                    "path": path,
                    "reference": tagged(left),
                    "candidate": tagged(right),
                }


def tagged(value):
    return {"present": False} if value is MISSING else {"present": True, "value": value}


def diff_fields(a, b, path="", depth=0):
    if a is not MISSING and b is not MISSING and canonical(a) == canonical(b):
        return
    if depth < 100 and isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b)):
            yield from diff_fields(
                a.get(key, MISSING),
                b.get(key, MISSING),
                path + "/" + key.replace("~", "~0").replace("/", "~1"),
                depth + 1,
            )
    elif depth < 100 and isinstance(a, list) and isinstance(b, list):
        for i in range(max(len(a), len(b))):
            yield from diff_fields(
                a[i] if i < len(a) else MISSING,
                b[i] if i < len(b) else MISSING,
                path + "/" + str(i),
                depth + 1,
            )
    else:
        yield path, a, b


def export_rows(path, rows, maximum):
    fd, temporary = tempfile.mkstemp(prefix=".reconcile-export-", dir=path.parent)
    hashed, size, count, total = hashlib.sha256(), 0, 0, 0
    try:
        with os.fdopen(fd, "wb") as stream:
            for row in rows:
                total += 1
                chunk = (canonical(row) + "\n").encode()
                if size + len(chunk) <= maximum:
                    stream.write(chunk)
                    hashed.update(chunk)
                    size += len(chunk)
                    count += 1
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        return {
            "path": str(path),
            "rows": count,
            "total_rows": total,
            "bytes": size,
            "sha256": hashed.hexdigest(),
            "truncated": count != total,
        }
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def report(store, metrics, reason=""):
    store.validate()
    ready = store.get("phase") == "indexed"
    summary = store.summary() if ready else None
    artifacts = {
        "database": str(store.directory / "reconcile.sqlite3"),
        "plan": str(store.directory / "reconcile-plan.json"),
    }
    truncated = False
    if ready:
        remaining = store.request.max_output_bytes
        for name, rows in zip(
            DETAILS, (store.occurrence_differences(), store.identity_differences(), store.field_differences())
        ):
            item = export_rows(store.directory / name, rows, remaining)
            remaining -= item["bytes"]
            truncated |= item["truncated"]
            artifacts[name] = item
    else:
        for name in DETAILS:
            path = store.directory / name
            if path.exists():
                path.unlink()
    accepted = False
    checks = {}
    sources = store.get("sources", [])
    if ready:
        checks = {
            "reference_occurrences_present": summary["reference_only_occurrences"] == 0,
            "unexpected_occurrences_allowed_or_absent": store.request.relation == "contains_reference"
            or summary["candidate_only_occurrences"] == 0,
            "source_completion": not store.request.require_complete_sources
            or all(s["evidence"]["completion"] == "complete" for s in sources),
            "detail_exports_complete": not truncated,
        }
        if store.request.identity_paths:
            ids = summary["identities"]
            checks["identity_values_present"] = (
                ids["missing_reference_rows"] == ids["missing_candidate_rows"] == 0
            )
            checks["identity_uniqueness"] = (
                not store.request.require_unique_identities
                or ids["duplicate_reference_groups"] == ids["duplicate_candidate_groups"] == 0
            )
        accepted = all(checks.values())
    if store.get("source_change"):
        path = store.directory / "source-change.json"
        atomic_write(path, json.dumps(store.get("source_change"), indent=2))
        artifacts["source_change"] = str(path)
    result = {
        "schema_version": 1,
        "at": utcnow(),
        "status": "complete" if ready and not truncated else "partial",
        "accepted": accepted,
        "phase": store.get("phase"),
        "relation": store.request.relation,
        "reason": "detail_output_budget" if truncated else reason,
        "checks": checks,
        "summary": summary,
        "inputs": sources,
        "progress": [
            {"side": "reference" if s == 0 else "candidate", "indexed_rows": n, "complete": bool(c)}
            for s, n, c in store.db.execute("SELECT side,rows,complete FROM inputs ORDER BY side")
        ],
        "metrics": metrics,
        "artifacts": artifacts,
        "limitations": [
            "Acceptance compares the selected input artifacts and projections; it does not establish all source records or an atomic snapshot.",
            "Original datasets are retained. Content comparisons preserve multiplicity; identity fields are caller-selected, not independently validated business identifiers.",
            "Input validation precedes the indexing deadline. Local integrity checks, SQL aggregation and exports can outlast that deadline.",
            "Private input, index and difference artifacts contain source values and are not encrypted.",
        ],
    }
    path = store.directory / "reconciliation.json"
    artifacts["report"] = str(path)
    atomic_write(path, json.dumps(result, indent=2))
    return result


def reconcile(request: ReconcileRequest, directory: Path):
    directory = directory.expanduser().absolute()
    no_symlink(directory)
    for source in (request.reference, request.candidate):
        path = Path(source.path)
        target = directory.resolve()
        if path.resolve().is_relative_to(target) or path.is_dir() and target.is_relative_to(path.resolve()):
            raise ValueError("Use a reconciliation directory separate from both input datasets")
        if directory.exists() and any(p.exists() and p.samefile(directory) for p in path.parents):
            raise ValueError("Reconciliation directory cannot contain an input dataset")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    no_symlink(directory / "reconcile.lock")
    store = None
    metrics = {"indexed_rows_this_run": 0, "validation_seconds": 0, "index_seconds": 0, "requests": 0}
    output_lock = FileLock(directory / "reconcile.lock", timeout=0)
    try:
        output_lock.acquire()
        with ExitStack() as stack:
            store = ReconcileStore(directory, request)
            stack.callback(store.db.close)
            if store.get("phase") == "source_changed":
                return report(store, metrics, "source_generation_changed_choose_new_directory")
            sources = [DatasetSource(s, request) for s in (request.reference, request.candidate)]
            for source in sources:
                stack.callback(source.close)
            locks = {str(s.lock_path.resolve()): s.lock_path for s in sources if s.lock_path}
            for _, path in sorted(locks.items()):
                no_symlink(path)
                stack.enter_context(FileLock(path, timeout=0))
            started = time.monotonic()
            snapshots = []
            for source in sources:
                source.prepare()
                snapshots.append(source.snapshot())
            metrics["validation_seconds"] = round(time.monotonic() - started, 3)
            store.bind(snapshots)
            if store.get("phase") == "source_changed":
                return report(store, metrics, "source_generation_changed_choose_new_directory")
            if store.get("phase") == "indexed":
                return report(store, metrics)
            started, reason = time.monotonic(), ""
            for side, source in enumerate(sources):
                old, complete = store.db.execute(
                    "SELECT rows,complete FROM inputs WHERE side=?", (side,)
                ).fetchone()
                if complete:
                    continue
                saved = iter(
                    store.db.execute(
                        "SELECT ordinal,payload,identity_key,provenance FROM records WHERE side=? ORDER BY ordinal",
                        (side,),
                    )
                )
                chunk, chunk_bytes = [], 0
                current_bytes = store.db.execute("SELECT sum(bytes) FROM inputs").fetchone()[0]
                exhausted = True
                for ordinal, body, provenance in source.scan():
                    key = identity(body, request.identity_paths)
                    if ordinal <= old:
                        if next(saved, None) != (
                            ordinal,
                            digest(body),
                            digest(key) if key is not None else None,
                            canonical(provenance),
                        ):
                            raise ValueError(
                                "Replayed input projection differs from reconciliation checkpoint"
                            )
                        continue
                    size = len(body.encode())
                    if (
                        metrics["indexed_rows_this_run"] + len(chunk) >= request.max_rows_per_run
                        or time.monotonic() - started >= request.max_index_seconds
                        or current_bytes + chunk_bytes + size > request.max_projected_bytes
                    ):
                        reason, exhausted = "index_row_time_or_projected_byte_budget", False
                        break
                    chunk.append((ordinal, body, key, provenance))
                    chunk_bytes += size
                    if len(chunk) >= 1000 or chunk_bytes >= 4_000_000:
                        store.append(side, chunk)
                        metrics["indexed_rows_this_run"] += len(chunk)
                        current_bytes += chunk_bytes
                        chunk, chunk_bytes = [], 0
                source.check_stable()
                store.append(side, chunk)
                metrics["indexed_rows_this_run"] += len(chunk)
                if exhausted:
                    if source.last_hash != snapshots[side]["sha256"]:
                        raise ValueError("Dataset changed between validation and indexing")
                    with store.db:
                        store.db.execute("UPDATE inputs SET complete=1 WHERE side=?", (side,))
                else:
                    break
            metrics["index_seconds"] = round(time.monotonic() - started, 3)
            if store.db.execute("SELECT count(*) FROM inputs WHERE complete=1").fetchone()[0] == 2:
                with store.db:
                    store.set("phase", "indexed")
            for source in sources:
                source.check_stable()
            return report(store, metrics, reason)
    except LockTimeout:
        return {
            "status": "busy",
            "accepted": False,
            "reason": "A reconciliation or source writer owns a required lock",
        }
    except (ValueError, sqlite3.Error, OSError, KeyError, TypeError) as exc:
        failure = {
            "status": "failed",
            "accepted": False,
            "reason": str(exc)[:1000],
            "error_type": type(exc).__name__,
            "metrics": metrics,
            "artifacts": {"report": str(directory / "reconciliation.json")},
        }
        if store is not None:
            atomic_write(directory / "reconciliation.json", json.dumps(failure, indent=2))
        else:
            failure["artifacts"] = {}
        return failure
    finally:
        output_lock.release()
