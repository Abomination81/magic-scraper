"""Sealed workflow entries and immutable, streamed artifact snapshots."""

import hashlib
import os
import time
from contextlib import contextmanager
from pathlib import Path

from .batch import no_symlink
from .batch_spec import digest
from .dataset_source import bounded_json, decode, file_mark
from .downloads import CHUNK
from .file_batch import FileStore
from .recipes import canonical

KINDS = {
    "job",
    "input",
    "handoff",
    "delivery",
    "association",
    "artifact",
    "issue",
    "runtime",
    "native_file",
    "file_link",
}


class AcquisitionLimit(ValueError):
    pass


def entry_hash(kind, key, body):
    return digest(canonical([kind, key, body]))


class AcquisitionStore(FileStore):
    def __init__(self, directory, limits, *, name="acquisition"):
        super().__init__(directory, name)
        self.limits = limits
        self.db.execute("""CREATE TABLE IF NOT EXISTS entries(
            kind TEXT NOT NULL,key TEXT NOT NULL,body TEXT NOT NULL,hash TEXT NOT NULL,
            bytes INTEGER NOT NULL,status TEXT NOT NULL,PRIMARY KEY(kind,key))""")
        self.db.execute("CREATE INDEX IF NOT EXISTS acquisition_ready ON entries(kind,status,key)")
        self.db.commit()
        self.inventory = self.get("inventory", {"count": 0, "bytes": 0, "xor": "0"})

    @contextmanager
    def transaction(self):
        before = dict(self.inventory)
        try:
            with self.db:
                yield
                self.set("inventory", self.inventory)
        except BaseException:
            self.inventory = before
            raise

    def read(self, kind, key, default=None):
        row = self.db.execute("SELECT body FROM entries WHERE kind=? AND key=?", (kind, key)).fetchone()
        return decode(row[0]) if row else default

    def rows(self, kind, status=None):
        query, args = "SELECT body FROM entries WHERE kind=?", [kind]
        if status is not None:
            query += " AND status=?"
            args.append(status)
        for (body,) in self.db.execute(query + " ORDER BY key", args):
            yield decode(body)

    def count(self, kind):
        return self.db.execute("SELECT count(*) FROM entries WHERE kind=?", (kind,)).fetchone()[0]

    def put(self, kind, key, value):
        try:
            body = bounded_json(value, self.limits.max_record_bytes)
        except ValueError as exc:
            raise AcquisitionLimit("checkpoint_record_limit") from exc
        size, hashed = len(body.encode()), entry_hash(kind, key, body)
        old = self.db.execute("SELECT hash,bytes FROM entries WHERE kind=? AND key=?", (kind, key)).fetchone()
        if old and old[0] == hashed:
            return
        if self.inventory["bytes"] + size - (old[1] if old else 0) > self.limits.max_checkpoint_bytes:
            raise AcquisitionLimit("checkpoint_byte_limit")
        self.inventory["count"] += int(old is None)
        self.inventory["bytes"] += size - (old[1] if old else 0)
        self.inventory["xor"] = str(
            int(self.inventory["xor"]) ^ int(hashed, 16) ^ (int(old[0], 16) if old else 0)
        )
        self.db.execute(
            "INSERT OR REPLACE INTO entries VALUES(?,?,?,?,?,?)",
            (kind, key, body, hashed, size, value.get("status", "")),
        )

    def validate(self):
        started, count, size, xor = time.monotonic(), 0, 0, 0
        for kind, key, body, hashed, nbytes, status in self.db.execute(
            "SELECT kind,key,substr(body,1,?),hash,bytes,status FROM entries",
            (self.limits.max_record_bytes + 1,),
        ):
            if time.monotonic() - started > self.limits.max_validation_seconds:
                raise ValueError("Acquisition validation time limit exceeded")
            if (
                kind not in KINDS
                or len(body.encode()) != nbytes
                or nbytes > self.limits.max_record_bytes
                or entry_hash(kind, key, body) != hashed
                or decode(body).get("status", "") != status
            ):
                raise ValueError("Acquisition entry integrity failed")
            count, size, xor = count + 1, size + nbytes, xor ^ int(hashed, 16)
        if {"count": count, "bytes": size, "xor": str(xor)} != self.inventory:
            raise ValueError("Acquisition checkpoint inventory changed")
        if size > self.limits.max_checkpoint_bytes:
            raise AcquisitionLimit("checkpoint_byte_limit")
        for job in self.rows("job"):
            if job["parent"] and self.read("job", job["parent"]) is None:
                raise ValueError("Acquisition dependency is missing")
        for association in self.rows("association"):
            if self.read("job", association["job"]) is None:
                raise ValueError("Acquisition association target is missing")
        total = sum(row["bytes"] for row in self.rows("artifact"))
        if self.get("snapshot_bytes", 0) != total:
            raise ValueError("Acquisition artifact byte inventory changed")


class Snapshots:
    def __init__(self, directory, store, limits):
        self.directory, self.store, self.limits = directory, store, limits
        self.path = directory / "snapshots"
        no_symlink(self.path)
        self.path.mkdir(mode=0o700, exist_ok=True)

    def check_path(self, path):
        path = Path(path).absolute()
        if not path.is_relative_to(self.directory):
            raise ValueError("Managed acquisition artifact escapes its output directory")
        for parent in [path, *path.parents]:
            no_symlink(parent)
            if parent == self.directory:
                break
        return path

    def prune_uncommitted(self):
        # Only this private content-addressed directory is eligible for orphan cleanup.
        for path in self.path.iterdir():
            no_symlink(path)
            if not path.is_file() or (len(path.name) != 64 and path.name != ".capture.tmp"):
                raise ValueError("Unrecognized file in acquisition snapshots")
            if self.store.read("artifact", digest(str(path))) is None:
                path.unlink()

    def hash_file(self, path, *, copy_to=None):
        no_symlink(path)
        mark = file_mark(path)
        if mark[2] > self.limits.max_snapshot_bytes:
            raise AcquisitionLimit("snapshot_file_byte_limit")
        started, hashed, size = time.monotonic(), hashlib.sha256(), 0
        with path.open("rb") as source:
            while chunk := source.read(CHUNK):
                hashed.update(chunk)
                size += len(chunk)
                if copy_to:
                    copy_to.write(chunk)
                if size > self.limits.max_snapshot_bytes:
                    raise AcquisitionLimit("snapshot_file_byte_limit")
                if time.monotonic() - started > self.limits.max_validation_seconds:
                    raise AcquisitionLimit("snapshot_validation_time_limit")
        if mark != file_mark(path):
            raise ValueError("Acquisition source changed while snapshotting")
        return {"sha256": hashed.hexdigest(), "bytes": size}

    def verify(self, receipt):
        path = self.check_path(receipt["path"])
        measured = self.hash_file(path)
        if any(receipt[k] != measured[k] for k in measured):
            raise ValueError("Acquisition artifact failed integrity verification")

    def register(self, receipt):
        key = digest(receipt["path"])
        old = self.store.read("artifact", key)
        if old and old != receipt:
            raise ValueError("Immutable acquisition artifact changed")
        total = self.store.get("snapshot_bytes", 0) + (0 if old else receipt["bytes"])
        if total > self.limits.max_snapshot_total_bytes:
            raise AcquisitionLimit("snapshot_total_byte_limit")
        self.store.set("snapshot_bytes", total)
        self.store.put("artifact", key, receipt)
        return receipt

    def pin(self, path):
        path = self.check_path(path)
        return self.register({"path": str(path), **self.hash_file(path)})

    def capture(self, path, expected=None):
        path = Path(path).expanduser().absolute()
        tmp = self.path / ".capture.tmp"
        no_symlink(tmp)
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            with os.fdopen(fd, "wb") as target:
                receipt = self.hash_file(path, copy_to=target)
                target.flush()
                os.fsync(target.fileno())
            if expected and any(expected.get(k) != receipt[k] for k in ("sha256", "bytes")):
                raise ValueError("Child artifact disagrees with its receipt")
            final = self.path / receipt["sha256"]
            no_symlink(final)
            if final.exists():
                self.verify({"path": str(final), **receipt})
            else:
                os.replace(tmp, final)
            return self.register({"path": str(final), **receipt})
        finally:
            tmp.unlink(missing_ok=True)
