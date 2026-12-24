"""Streamed content-addressed binary archive coordinated with its caller's SQLite transaction."""

import hashlib
import os
from pathlib import Path

from .batch import no_symlink
from .downloads import CHUNK


def validate_references(value, db):
    """Every retained binary pointer must resolve to the committed content index."""
    if isinstance(value, list):
        for item in value:
            validate_references(item, db)
    elif isinstance(value, dict):
        if "$binary" in value:
            ref = value["$binary"]
            if set(value) != {"$binary"} or not isinstance(ref, dict):
                raise ValueError("Invalid document binary reference")
            saved = db.execute("SELECT offset,bytes FROM blobs WHERE hash=?", (ref.get("sha256"),)).fetchone()
            if saved is None or saved != (ref.get("offset"), ref.get("bytes")):
                raise ValueError("Document binary reference disagrees with archive")
        else:
            for item in value.values():
                validate_references(item, db)


class BinaryArchive:
    def __init__(self, directory, db, max_blob_bytes, tick):
        self.db, self.max_blob_bytes, self.tick = db, max_blob_bytes, tick
        db.execute(
            "CREATE TABLE IF NOT EXISTS blobs(hash TEXT PRIMARY KEY,offset INTEGER NOT NULL,bytes INTEGER NOT NULL)"
        )
        path = directory / "blobs.bin"
        no_symlink(path)
        self.stream = os.fdopen(
            os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600), "r+b"
        )
        self.size = 0
        try:
            self.validate()
        except BaseException:
            self.stream.close()
            raise

    def validate(self):
        db, max_blob_bytes = self.db, self.max_blob_bytes
        for hashed, offset, size in db.execute(
            "SELECT hash,offset,bytes FROM blobs ORDER BY offset,bytes,hash"
        ):
            self.tick()
            if offset != self.size or size < 0 or size > max_blob_bytes:
                raise ValueError("Binary archive index corrupt or exceeds blob bound")
            check, left = hashlib.sha256(), size
            while left:
                self.tick()
                data = self.stream.read(min(left, CHUNK))
                if not data:
                    raise ValueError("Binary archive is shorter than checkpoint")
                check.update(data)
                left -= len(data)
            if check.hexdigest() != hashed:
                raise ValueError("Binary archive hash mismatch")
            self.size += size
        if self.stream.seek(0, 2) < self.size:
            raise ValueError("Binary archive truncated")
        self.stream.truncate(self.size)

    def append(self, path, expected, remaining):
        path = Path(path)
        no_symlink(path)
        size = path.stat().st_size
        if size != expected["bytes"] or size > self.max_blob_bytes:
            raise ValueError("Worker binary size mismatch or bound exceeded")
        prior = self.db.execute(
            "SELECT offset,bytes FROM blobs WHERE hash=?", (expected["sha256"],)
        ).fetchone()
        if not prior and size > remaining:
            raise ValueError("output_byte_budget_exhausted")
        offset = prior[0] if prior else self.size
        self.stream.seek(self.size)
        check = hashlib.sha256()
        with path.open("rb") as source:
            while chunk := source.read(CHUNK):
                check.update(chunk)
                if not prior:
                    self.stream.write(chunk)
        if check.hexdigest() != expected["sha256"] or prior and prior[1] != size:
            raise ValueError("Worker binary checksum mismatch")
        if not prior:
            self.db.execute("INSERT INTO blobs VALUES (?,?,?)", (check.hexdigest(), offset, size))
            self.size += size
        return {
            "$binary": {
                "sha256": check.hexdigest(),
                "offset": offset,
                "bytes": size,
                "kind": expected["kind"],
                "extension": expected["extension"],
            }
        }

    def flush(self):
        self.stream.flush()
        os.fsync(self.stream.fileno())

    def rollback(self, size):
        self.stream.seek(size)
        self.stream.truncate(size)
        self.size = size

    def close(self):
        self.stream.close()
