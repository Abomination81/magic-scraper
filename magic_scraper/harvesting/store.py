"""SQLite page transactions, record deduplication and atomic JSONL exports."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path

from ..models import utcnow
from ..recipes import MISSING, CollectionRecipe, canonical, pointer, recipe_identity, request_identity
from ..urls import safe_url
from .checkpoint import expected_count, initial_state


def sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


class JobStore:
    def __init__(self, directory: Path, recipe: CollectionRecipe, body=None, *, validation_deadline=None):
        self.validation_deadline = validation_deadline
        self.tick()
        self.directory = directory.expanduser().absolute()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.directory / "job.sqlite3"
        self.db = None
        existing_database = self.path.exists()
        for name in ("job.sqlite3", "job.sqlite3-wal", "job.sqlite3-shm", "records.jsonl", "job.json"):
            if (self.directory / name).is_symlink():
                raise ValueError("Job artifacts cannot be symbolic links")
        if not self.path.exists() and any(p.name != "job.lock" for p in self.directory.iterdir()):
            raise ValueError("Choose an empty job directory; existing files have no matching job")
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
        db = sqlite3.connect(self.path, timeout=5)
        try:
            if self.validation_deadline is not None:
                db.set_progress_handler(lambda: int(time.monotonic() > self.validation_deadline), 10000)
            if existing_database:
                if not db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
                ).fetchone():
                    raise ValueError(
                        "Existing database has no recognized collection job; choose a new directory"
                    )
                if not db.execute("SELECT 1 FROM meta WHERE key='state'").fetchone():
                    raise ValueError(
                        "Existing database has no committed collection identity; choose a new directory"
                    )
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA cache_size=-4096")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS records(
                    key TEXT PRIMARY KEY, ordinal INTEGER UNIQUE NOT NULL,
                    body TEXT NOT NULL, body_hash TEXT NOT NULL, page INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS pages(
                    number INTEGER PRIMARY KEY, url_hash TEXT UNIQUE NOT NULL,
                    url TEXT NOT NULL, body_hash TEXT NOT NULL, rows_hash TEXT NOT NULL,
                    row_count INTEGER NOT NULL, added INTEGER NOT NULL, committed_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS attempts(
                    id INTEGER PRIMARY KEY, url TEXT NOT NULL, state TEXT NOT NULL,
                    reason TEXT NOT NULL, at TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS pages_rows_hash ON pages(rows_hash);
                CREATE INDEX IF NOT EXISTS records_page_ordinal ON records(page,ordinal);
            """)
            self.db = db
            identity = sha(recipe_identity(recipe))
            state = self.get("state")
            if existing_database and not isinstance(state, dict):
                raise ValueError("Invalid collection checkpoint state")
            if state is None:
                state = initial_state(recipe, body, identity)
                with db:
                    self.set("state", state)
            if state.get("schema_version") != 1 or state.get("recipe_hash") != identity:
                raise ValueError(
                    "Recipe changed; choose a new job directory to preserve the dataset contract"
                )
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("Job database failed SQLite integrity verification")
            self.state = state
            self.tick()
        except sqlite3.Error as exc:
            db.close()
            self.tick()
            raise ValueError("Cannot open or verify the collection database") from exc
        except BaseException:
            db.close()
            raise

    def tick(self):
        if self.validation_deadline is not None and time.monotonic() > self.validation_deadline:
            raise ValueError("Collection validation time budget exceeded")

    def get(self, key):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def set(self, key, value):
        self.db.execute(
            "INSERT INTO meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, canonical(value)),
        )

    def update(self, **values):
        state = {**self.state, **values, "updated_at": utcnow()}
        with self.db:
            self.set("state", state)
        self.state = state

    def fail(self, url, status, reason, **extra):
        state = {**self.state, **extra, "status": status, "reason": reason, "updated_at": utcnow()}
        with self.db:
            self.db.execute(
                "INSERT INTO attempts(url,state,reason,at) VALUES (?,?,?,?)",
                (safe_url(url), status, reason, utcnow()),
            )
            self.set("state", state)
        self.state = state

    def validate_anchor(self):
        state = self.state
        anchor = self.get("anchor")
        if not isinstance(anchor, dict) or not isinstance(anchor.get("url"), str):
            raise ValueError("Invalid collection checkpoint anchor")
        metadata = anchor.get("metadata")
        first = self.db.execute("SELECT url_hash,rows_hash FROM pages WHERE number=1").fetchone()
        identity = request_identity(anchor["url"], anchor.get("body"))
        if (
            not isinstance(metadata, dict)
            or metadata.get("total") != state.get("source_total")
            or metadata.get("snapshot") != state.get("snapshot")
            or first != (sha(identity), anchor.get("rows_hash"))
        ):
            raise ValueError("Collection checkpoint anchor disagrees with the first page")

    def has_request(self, identity):
        match = self.db.execute("SELECT 1 FROM pages WHERE url_hash=?", (sha(identity),)).fetchone()
        return match is not None

    def has_page_rows(self, rows):
        match = self.db.execute(
            "SELECT 1 FROM pages WHERE rows_hash=? LIMIT 1", (sha(canonical(rows)),)
        ).fetchone()
        return match is not None

    def recent_failures(self):
        return [
            dict(zip(("state", "reason", "url", "at"), row))
            for row in self.db.execute("SELECT state,reason,url,at FROM attempts ORDER BY id DESC LIMIT 20")
        ]

    @staticmethod
    def stable_key(row, paths):
        keys = [pointer(row, path) for path in paths]
        if any(type(k) not in (str, int) or k == "" for k in keys):
            raise ValueError("stable_record_key_missing_or_invalid")
        return sha(canonical(keys))

    def prepare_records(self, rows, plan, url):
        unique = {}
        for index, row in enumerate(rows):
            for field in plan["required_fields"]:
                value = pointer(row, field)
                if (
                    value is MISSING
                    or value is None
                    or (isinstance(value, str) and not value.strip())
                    or (isinstance(value, (dict, list)) and not value)
                ):
                    raise ValueError("required_field_missing:" + field)
            body = canonical(row)
            body_hash = sha(body)
            # Identical values can be distinct source rows. Without a stable key,
            # preserve their page positions instead of silently collapsing them.
            key = (
                self.stable_key(row, plan["key_paths"]) if plan["key_paths"] else sha(canonical([url, index]))
            )
            if key in unique and unique[key][1] != body_hash:
                raise ValueError("conflicting_record_values_for_same_key")
            unique[key] = (body, body_hash)
        existing = {}
        keys = list(unique)
        for start in range(0, len(keys), 500):
            batch = keys[start : start + 500]
            marks = ",".join("?" for _ in batch)
            existing.update(
                self.db.execute(f"SELECT key,body_hash FROM records WHERE key IN ({marks})", batch)
            )
        for key, old_hash in existing.items():
            if old_hash != unique[key][1]:
                raise ValueError("record_changed_between_pages")
        new = {k: v for k, v in unique.items() if k not in existing}
        return new, len(rows) - len(new)

    def commit_page(
        self,
        url,
        observation,
        rows,
        plan,
        next_url,
        terminal,
        meta,
        new,
        duplicates,
        *,
        body=None,
        next_body=None,
        checkpoint=None,
    ):
        number = self.state["page_count"] + 1
        row_count = self.state["row_count"] + len(new)
        state = {
            **self.state,
            "plan": plan,
            "next_url": next_url,
            "next_body": next_body,
            "row_count": row_count,
            "page_count": number,
            "duplicates": self.state["duplicates"] + duplicates,
            "records_bytes": self.state["records_bytes"] + sum(len(b.encode()) + 1 for b, _ in new.values()),
            "failure_count": 0,
            "retry_after_at": 0,
            "reason": "",
            "terminal_reason": terminal,
            "source_total": meta["total"] if meta["total"] is not None else self.state["source_total"],
            "snapshot": meta["snapshot"],
            "snapshot_initialized": True,
            "updated_at": utcnow(),
            "status": "complete" if next_url is None else "partial",
        }
        expected = expected_count(state)
        if next_url is None and expected is not None and row_count != expected:
            state.update(status="incomplete", reason="record_count_mismatch")
        rows_hash = sha(canonical(rows))
        with self.db:
            self.db.executemany(
                "INSERT INTO records(key,ordinal,body,body_hash,page) VALUES (?,?,?,?,?)",
                (
                    (key, self.state["row_count"] + i, body, body_hash, number)
                    for i, (key, (body, body_hash)) in enumerate(new.items(), 1)
                ),
            )
            self.db.execute(
                "INSERT INTO pages VALUES (?,?,?,?,?,?,?,?)",
                (
                    number,
                    sha(request_identity(url, body)),
                    safe_url(url),
                    observation.content_hash,
                    rows_hash,
                    len(rows),
                    len(new),
                    utcnow(),
                ),
            )
            if number == 1:
                self.set("anchor", {"url": url, "body": body, "rows_hash": rows_hash, "metadata": meta})
            if checkpoint:
                checkpoint(self.db)
            self.set("state", state)
        self.state = state

    def export(self):
        path = self.directory / "records.jsonl"
        fd, temp = tempfile.mkstemp(prefix=".export-", dir=self.directory)
        hashed, count, size = hashlib.sha256(), 0, 0
        try:
            with os.fdopen(fd, "wb") as stream:
                for body, body_hash in self.db.execute("SELECT body,body_hash FROM records ORDER BY ordinal"):
                    self.tick()
                    if sha(body) != body_hash:
                        raise ValueError("Stored record failed integrity verification")
                    chunk = (body + "\n").encode()
                    stream.write(chunk)
                    hashed.update(chunk)
                    count += 1
                    size += len(chunk)
                stream.flush()
                os.fsync(stream.fileno())
            if count != self.state["row_count"] or size != self.state["records_bytes"]:
                raise ValueError("Stored record totals disagree with the committed checkpoint")
            os.replace(temp, path)
            return {"path": str(path), "rows": count, "bytes": size, "sha256": hashed.hexdigest()}
        finally:
            if os.path.exists(temp):
                os.unlink(temp)
