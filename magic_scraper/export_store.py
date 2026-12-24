"""Sealed export-job state, poll evidence and immutable result manifests."""

import hashlib
import time

from .batch_spec import digest
from .dataset_source import bounded_json, decode
from .file_batch import FileItem, FileStore, export_jsonl
from .recipes import canonical
from .urls import clean


class ExportStore(FileStore):
    def __init__(self, directory, limits):
        super().__init__(directory, "export")
        self.limits = limits
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS events(number INTEGER PRIMARY KEY,body TEXT NOT NULL,hash TEXT NOT NULL,bytes INTEGER NOT NULL);
          CREATE TABLE IF NOT EXISTS files(number INTEGER PRIMARY KEY,body TEXT NOT NULL,hash TEXT NOT NULL,bytes INTEGER NOT NULL);
        """)
        self.db.commit()

    def state(self):
        state = self.get("state")
        if state is not None and digest(canonical(state)) != self.get("state_hash"):
            raise ValueError("Export state integrity failed")
        return state

    def save(self, state, event=None):
        if event is not None:
            body = bounded_json(event, self.limits.max_record_bytes)
            number = state["events"] + 1
            hashed = digest(canonical([number, state["event_hash"], body]))
            size = len(body.encode())
            if state["metadata_bytes"] + state["file_metadata_bytes"] + size > self.limits.max_metadata_bytes:
                raise ValueError("Export metadata byte limit exceeded")
            self.db.execute("INSERT INTO events VALUES(?,?,?,?)", (number, body, hashed, size))
            state.update(events=number, event_hash=hashed, metadata_bytes=state["metadata_bytes"] + size)
        body = bounded_json(state, self.limits.max_record_bytes)
        self.set("state", state)
        self.set("state_hash", digest(body))

    def manifest(self, state, items):
        if state["files"]:
            raise ValueError("Export file manifest is already sealed")
        hashed, count, size = hashlib.sha256(), 0, 0
        for item in items:
            count += 1
            if count > self.limits.max_items:
                raise ValueError("Export file count limit exceeded")
            body = bounded_json(item.model_dump(), self.limits.max_line_bytes)
            n = len(body.encode())
            size += n
            if size + state["metadata_bytes"] > self.limits.max_metadata_bytes:
                raise ValueError("Export manifest metadata limit exceeded")
            h = digest(body)
            self.db.execute("INSERT INTO files VALUES(?,?,?,?)", (count, body, h, n))
            hashed.update((h + "\n").encode())
        state.update(files=count, files_hash=hashed.hexdigest(), file_metadata_bytes=size)

    def validate(self):
        state = self.state()
        if state is None:
            if (
                self.db.execute("SELECT count(*) FROM events").fetchone()[0]
                or self.db.execute("SELECT count(*) FROM files").fetchone()[0]
            ):
                raise ValueError("Export checkpoint has unbound entries")
            return
        started, count, size, previous = time.monotonic(), 0, 0, ""
        for number, body, hashed, nbytes in self.db.execute(
            "SELECT number,substr(body,1,?),hash,bytes FROM events ORDER BY number",
            (self.limits.max_record_bytes + 1,),
        ):
            count += 1
            if (
                number != count
                or digest(canonical([number, previous, body])) != hashed
                or len(body.encode()) != nbytes
                or nbytes > self.limits.max_record_bytes
            ):
                raise ValueError("Export event chain integrity failed")
            decode(body)
            previous, size = hashed, size + nbytes
            if time.monotonic() - started > self.limits.max_validation_seconds:
                raise ValueError("Export validation time limit exceeded")
        if (count, size, previous) != (state["events"], state["metadata_bytes"], state["event_hash"]):
            raise ValueError("Export event inventory changed")
        hashed, count, size = hashlib.sha256(), 0, 0
        for number, body, h, nbytes in self.db.execute(
            "SELECT number,substr(body,1,?),hash,bytes FROM files ORDER BY number",
            (self.limits.max_line_bytes + 1,),
        ):
            count += 1
            if (
                number != count
                or digest(body) != h
                or len(body.encode()) != nbytes
                or nbytes > self.limits.max_line_bytes
            ):
                raise ValueError("Export manifest integrity failed")
            FileItem.model_validate(decode(body))
            size += nbytes
            hashed.update((h + "\n").encode())
            if time.monotonic() - started > self.limits.max_validation_seconds:
                raise ValueError("Export validation time limit exceeded")
        if (count, size, hashed.hexdigest()) != (
            state["files"],
            state["file_metadata_bytes"],
            state["files_hash"],
        ):
            raise ValueError("Export manifest inventory changed")
        if size + state["metadata_bytes"] > self.limits.max_metadata_bytes:
            raise ValueError("Export metadata byte limit exceeded")

    def files(self):
        for (body,) in self.db.execute("SELECT body FROM files ORDER BY number"):
            yield decode(body)

    def exports(self):
        artifacts = {"manifest": export_jsonl(self.directory / "manifest.private.jsonl", self.files())}
        artifacts["files"] = export_jsonl(
            self.directory / "export-files.jsonl", (clean(x) for x in self.files())
        )
        artifacts["events"] = export_jsonl(
            self.directory / "events.jsonl",
            (clean(decode(body)) for (body,) in self.db.execute("SELECT body FROM events ORDER BY number")),
        )
        return artifacts
