"""Incremental, checksummed resource queue and evidence graph on disk."""

import hashlib
import time
from contextlib import contextmanager

from .dataset_source import bounded_json, decode
from .file_batch import FileStore
from .models import ApiOperation, Edge, Evidence, Node
from .recipes import canonical
from .frontier_spec import ResourceItem


class FrontierLimit(ValueError):
    pass


KINDS = {"task", "association", "node", "edge", "evidence", "api", "import", "runtime", "recovery"}
STATUSES = {
    "pending",
    "done",
    "retry",
    "failed",
    "blocked",
    "excluded",
    "download",
    "export",
    "hub",
    "tableau",
    "depth_boundary",
    "recovered",
}


def entry_hash(kind, key, body):
    return hashlib.sha256(canonical([kind, key, body]).encode()).hexdigest()


class FrontierStore(FileStore):
    def __init__(self, directory, limits):
        super().__init__(directory, "frontier")
        self.limits = limits
        self.db.execute("""CREATE TABLE IF NOT EXISTS entries(
            kind TEXT NOT NULL,key TEXT NOT NULL,body TEXT NOT NULL,hash TEXT NOT NULL,bytes INTEGER NOT NULL,
            status TEXT NOT NULL,depth INTEGER NOT NULL,retry_at REAL NOT NULL,PRIMARY KEY(kind,key))""")
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS frontier_ready ON entries(kind,status,depth,retry_at,key)"
        )
        self.db.commit()
        self.inventory = self.get("inventory", {"count": 0, "bytes": 0, "xor": "0"})
        self.task_count = self.db.execute("SELECT count(*) FROM entries WHERE kind='task'").fetchone()[0]

    @contextmanager
    def transaction(self):
        before = dict(self.inventory)
        before_tasks = self.task_count
        try:
            with self.db:
                yield
                self.set("inventory", self.inventory)
        except BaseException:
            self.inventory = before
            self.task_count = before_tasks
            raise

    def read(self, kind, key, default=None):
        row = self.db.execute("SELECT body FROM entries WHERE kind=? AND key=?", (kind, key)).fetchone()
        return decode(row[0]) if row else default

    def put(self, kind, key, value):
        try:
            body = bounded_json(value, self.limits.max_record_bytes)
        except ValueError as exc:
            raise FrontierLimit("checkpoint_record_limit") from exc
        size, hashed = len(body.encode()), entry_hash(kind, key, body)
        old = self.db.execute("SELECT hash,bytes FROM entries WHERE kind=? AND key=?", (kind, key)).fetchone()
        if old and old[0] == hashed:
            return
        if self.inventory["bytes"] + size - (old[1] if old else 0) > self.limits.max_checkpoint_bytes:
            raise FrontierLimit("checkpoint_byte_limit")
        self.inventory["count"] += int(old is None)
        if kind == "task" and old is None:
            self.task_count += 1
        self.inventory["bytes"] += size - (old[1] if old else 0)
        self.inventory["xor"] = str(
            int(self.inventory["xor"]) ^ int(hashed, 16) ^ (int(old[0], 16) if old else 0)
        )
        status, depth, retry_at = (
            (value["status"], value["depth"], value["retry_at"]) if kind == "task" else ("", 0, 0)
        )
        self.db.execute(
            "INSERT OR REPLACE INTO entries VALUES(?,?,?,?,?,?,?,?)",
            (kind, key, body, hashed, size, status, depth, retry_at),
        )

    def rows(self, kind):
        for (body,) in self.db.execute("SELECT body FROM entries WHERE kind=? ORDER BY key", (kind,)):
            yield decode(body)

    def count(self, kind):
        if kind == "task":
            return self.task_count
        return self.db.execute("SELECT count(*) FROM entries WHERE kind=?", (kind,)).fetchone()[0]

    def exists(self, kind, key):
        return (
            self.db.execute("SELECT 1 FROM entries WHERE kind=? AND key=?", (kind, key)).fetchone()
            is not None
        )

    def validate(self):
        started, count, size, xor = time.monotonic(), 0, 0, 0
        for kind, key, body, hashed, nbytes, status, depth, retry_at in self.db.execute(
            "SELECT kind,key,substr(body,1,?),hash,bytes,status,depth,retry_at FROM entries ORDER BY kind,key",
            (self.limits.max_record_bytes + 1,),
        ):
            if time.monotonic() - started > self.limits.max_validation_seconds:
                raise ValueError("Frontier validation time limit exceeded")
            if (
                kind not in KINDS
                or len(body.encode()) != nbytes
                or nbytes > self.limits.max_record_bytes
                or entry_hash(kind, key, body) != hashed
            ):
                raise ValueError("Frontier entry integrity failed")
            obj = decode(body)
            count, size, xor = count + 1, size + nbytes, xor ^ int(hashed, 16)
            if size > self.limits.max_checkpoint_bytes:
                raise ValueError("Existing frontier exceeds max_checkpoint_bytes")
            if kind == "task":
                item = ResourceItem.model_validate(obj["item"])
                if (
                    item.id != key
                    or status not in STATUSES
                    or status != obj["status"]
                    or depth != obj["depth"]
                    or retry_at != obj["retry_at"]
                    or depth < 0
                    or obj["attempts"] < 0
                ):
                    raise ValueError("Frontier task index disagrees with its resource")
            elif status or depth or retry_at:
                raise ValueError("Non-task entry has a task index")
            if kind in {"node", "edge", "evidence", "api"}:
                {"node": Node, "edge": Edge, "evidence": Evidence, "api": ApiOperation}[kind].model_validate(
                    obj
                )
        if {"count": count, "bytes": size, "xor": str(xor)} != self.inventory:
            raise ValueError("Frontier inventory integrity failed")
        if self.count("task") > self.limits.max_resources:
            raise ValueError("Existing frontier exceeds max_resources")
        for assoc in self.rows("association"):
            if (
                not self.exists("task", assoc["target"])
                or assoc.get("parent")
                and not self.exists("task", assoc["parent"])
            ):
                raise ValueError("Frontier association has a missing resource")
        for edge in self.rows("edge"):
            if not self.exists("node", edge["source"]) or not self.exists("node", edge["target"]):
                raise ValueError("Frontier graph contains a missing node")
        lookups = (
            lambda key: self.read("node", key),
            lambda key: self.read("evidence", key),
            lambda source, target, relation: self.read("edge", canonical([source, target, relation])),
        )
        for kind in ("node", "edge", "api"):
            for obj in self.rows(kind):
                if any(not self.exists("evidence", e) for e in obj["evidence_ids"]):
                    raise ValueError("Frontier graph contains missing evidence")
                if kind == "node" and obj["kind"] in ("event_contract", "openapi_contract"):
                    if obj["kind"] == "event_contract":
                        from .event_contracts import validate_node
                    else:
                        from .openapi_contracts import validate_node

                    validate_node(obj, *lookups)
                if kind == "node" and obj["kind"] == "openapi_exchange":
                    from .openapi_links import validate_node

                    validate_node(obj, self.limits.requests_dir)

        from .openapi_links import validate_bindings

        validate_bindings(
            [n for n in self.rows("node") if n["kind"].startswith("openapi_")],
            *lookups,
            self.limits.requests_dir,
        )

    def next_task(self, now):
        row = self.db.execute(
            """SELECT key,body FROM entries WHERE kind='task'
            AND status IN ('pending','retry') AND retry_at<=? ORDER BY depth,key LIMIT 1""",
            (now,),
        ).fetchone()
        return (row[0], decode(row[1])) if row else None

    def merge(self, report):
        for kind, objects in (
            ("evidence", report["graph"]["evidence"]),
            ("node", report["graph"]["nodes"]),
            ("edge", report["graph"]["edges"]),
            ("api", report["api_catalog"]),
        ):
            for item in objects:
                key = (
                    canonical([item["source"], item["target"], item["relation"]])
                    if kind == "edge"
                    else item["id"]
                )
                old = self.read(kind, key)
                if old and kind == "api" and (old.get("stream") or item.get("stream")):
                    if not old.get("stream") or not item.get("stream"):
                        raise ValueError("Stream observation identity conflicts with a normal API")
                    for field in ("connection", "context_sha256", "protocol", "first_ordinal"):
                        if old["stream"][field] != item["stream"][field]:
                            raise ValueError("Stream observation identity changed")
                    if old["stream"]["last_ordinal"] == item["stream"]["last_ordinal"] and old != item:
                        raise ValueError("Stream observation prefix changed")
                    # Each row describes one exact journal prefix. Do not union
                    # counters/fields from different prefixes into a fabricated snapshot.
                    if old["stream"]["last_ordinal"] > item["stream"]["last_ordinal"]:
                        continue
                    self.put(kind, key, item)
                    continue
                if old:
                    if kind == "evidence":
                        continue
                    merged = {**old, **item}
                    for field in (
                        "evidence_ids",
                        "sources",
                        "response_fields",
                        "populated_fields",
                        "pagination_hints",
                    ):
                        if field in old:
                            merged[field] = sorted(set(old[field]) | set(item[field]))
                    if kind == "node":
                        merged["attributes"] = {**old["attributes"], **item["attributes"]}
                        merged["label"] = item["label"] or old["label"]
                    ranks = {"stale": -1, "candidate": 0, "observed": 1, "validated": 2}
                    if "state" in old and ranks[old["state"]] > ranks[item["state"]]:
                        merged["state"] = old["state"]
                    if kind == "api":
                        merged["record_count_observed"] = max(
                            old["record_count_observed"], item["record_count_observed"]
                        )
                        if item["response_kind"] == "unknown":
                            for field in ("response_kind", "row_path", "status_code", "effect", "reason"):
                                merged[field] = old[field]
                    item = merged
                self.put(kind, key, item)
