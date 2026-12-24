"""Locked, read-only file-queue snapshots for downstream local extraction."""

import hashlib
import fnmatch
import sqlite3
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .batch import no_symlink
from .batch_spec import digest, read_json
from .dataset_source import decode, file_mark
from .downloads import CHUNK
from .file_batch import FileItem
from .recipes import canonical
from .urls import clean


def source_name(item):
    return item.get("name") or unquote(urlsplit(item.get("url", "")).path.rsplit("/", 1)[-1])


class FileSource:
    def __init__(self, path, limits):
        self.path = Path(path).expanduser().absolute()
        self.limits = limits
        self.db = None
        self.started = time.monotonic()
        self.bytes = 0
        no_symlink(self.path)
        for name in (
            "files.sqlite3",
            "files.sqlite3-wal",
            "files.sqlite3-shm",
            "report.json",
            "files.jsonl",
            "associations.jsonl",
            "files",
            "files.lock",
        ):
            no_symlink(self.path / name)

    def tick(self):
        if time.monotonic() - self.started > self.limits.max_validation_seconds:
            raise ValueError("Source validation time bound exceeded")

    def open(self):
        checkpoint = self.path / "files.sqlite3"
        if not checkpoint.is_file():
            raise ValueError("source_dir must be a completed file queue (for Hub jobs, use downloads/)")
        self.db = sqlite3.connect(checkpoint.as_uri() + "?mode=ro", uri=True)
        self.db.execute("PRAGMA trusted_schema=OFF")
        self.db.execute("PRAGMA query_only=ON")
        self.db.execute("PRAGMA cache_size=-4096")
        self.db.execute("BEGIN")
        if (
            self.db.execute("PRAGMA quick_check").fetchone()[0] != "ok"
            or self.db.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ValueError("Source file queue integrity failed")
        self.report = read_json(self.path / "report.json")[0]
        if (
            not self.report.get("accepted")
            or self.db.execute("SELECT 1 FROM tasks WHERE status!='complete' LIMIT 1").fetchone()
        ):
            raise ValueError("Source file queue is not complete")
        if self.db.execute("SELECT count(*) FROM tasks").fetchone()[0] > self.limits.max_files:
            raise ValueError("Source exceeds max_files")

    def verify_export(self, name, expected):
        path = self.path / (name + ".jsonl")
        mark = file_mark(path)
        hashed, count, size = hashlib.sha256(), 0, 0
        with path.open("rb") as stream:
            for row in expected:
                self.tick()
                raw = stream.readline(self.limits.max_metadata_bytes + 1)
                if len(raw) > self.limits.max_metadata_bytes or not raw or decode(raw) != row:
                    raise ValueError("Source catalog disagrees with file checkpoint: " + name)
                hashed.update(raw)
                size += len(raw)
                count += 1
            if stream.read(1):
                raise ValueError("Source catalog has extra entries: " + name)
        receipt = self.report["artifacts"][name]
        if (count, size, hashed.hexdigest()) != (
            receipt["rows"],
            receipt["bytes"],
            receipt["sha256"],
        ) or file_mark(path) != mark:
            raise ValueError("Source catalog receipt mismatch: " + name)

    def task_rows(self):
        for key, body, status, attempts, result in self.db.execute(
            "SELECT id,item,status,attempts,result FROM tasks ORDER BY id"
        ):
            item = FileItem.model_validate(decode(body))
            contract = self.db.execute("SELECT contract FROM tasks WHERE id=?", (key,)).fetchone()[0]
            if item.id != key or item.transfer_contract() != contract:
                raise ValueError("Source file task contract changed")
            yield {
                "task": key,
                "item": clean(item.model_dump()),
                "status": status,
                "attempts": attempts,
                "file": str(self.path / "files" / (key + ".bin")),
                "result": decode(result),
            }

    def associations(self):
        count = 0
        for ordinal, key, body, status, result, contract in self.db.execute(
            "SELECT a.ordinal,a.task,a.item,t.status,t.result,t.contract FROM associations a JOIN tasks t ON t.id=a.task ORDER BY a.ordinal"
        ):
            count += 1
            item = FileItem.model_validate(decode(body))
            if ordinal != count or item.id != key or item.transfer_contract() != contract:
                raise ValueError("Source association inventory corrupt")
            yield {
                "ordinal": ordinal,
                "task": key,
                "item": clean(item.model_dump()),
                "status": status,
                "file": str(self.path / "files" / (key + ".bin")),
                "result": {
                    k: v
                    for k, v in decode(result).items()
                    if k in ("sha256", "bytes", "content_type", "integrity", "reason")
                },
            }
        receipt = decode(self.db.execute("SELECT value FROM meta WHERE key='manifest'").fetchone()[0])
        if count != receipt["associations"]:
            raise ValueError("Source association count disagrees with imported manifest")
        if self.db.execute(
            "SELECT id FROM tasks WHERE NOT EXISTS (SELECT 1 FROM associations WHERE task=tasks.id) LIMIT 1"
        ).fetchone():
            raise ValueError("Source contains an unassociated file task")

    def prepare(self):
        self.verify_export("files", self.task_rows())
        self.verify_export("associations", self.associations())

    def files(self, *, observed_type=False):
        for row in self.task_rows():
            path = Path(row["file"])
            no_symlink(path)
            mark = file_mark(path)
            self.bytes += mark[2]
            if self.bytes > self.limits.max_input_bytes:
                raise ValueError("Source files exceed max_input_bytes")
            hashed = hashlib.sha256()
            with path.open("rb") as stream:
                while chunk := stream.read(CHUNK):
                    hashed.update(chunk)
                    self.tick()
                stream.seek(0)
                magic = stream.read(4)
            result, item = row["result"], row["item"]
            if hashed.hexdigest() != result["sha256"] or mark[2] != result["bytes"]:
                raise ValueError("Source payload failed SHA-256/size verification")
            if (
                item["expected_sha256"]
                and hashed.hexdigest() != item["expected_sha256"]
                or item["expected_size"] is not None
                and item["expected_size"] != mark[2]
            ):
                raise ValueError("Source payload disagrees with expected hash/size")
            no_symlink(path.with_suffix(".bin.download.json"))
            receipt = read_json(path.with_suffix(".bin.download.json"))[0]
            if (
                receipt["status"] != "complete"
                or receipt["source_hash"] != row["task"]
                or receipt["prefix_sha256"] != hashed.hexdigest()
                or receipt["bytes"] != mark[2]
            ):
                raise ValueError("Source download receipt disagrees with payload")
            if file_mark(path) != mark:
                raise ValueError("Source file changed during validation")
            value = {
                "id": row["task"],
                "file": str(path),
                "name": item["name"],
                "sha256": hashed.hexdigest(),
                "bytes": mark[2],
                "item": item,
                "magic": magic.hex(),
                "mark": mark,
            }
            if observed_type:
                value["observed_content_type"] = result.get("content_type", "")
            yield value

    def selected_names(self, key, include, exclude, *, url_names=False):
        for (body,) in self.db.execute("SELECT item FROM associations WHERE task=? ORDER BY ordinal", (key,)):
            self.tick()
            item = decode(body)
            name = source_name(item) if url_names else item["name"]
            if any(fnmatch.fnmatchcase(name, p) for p in include) and not any(
                fnmatch.fnmatchcase(name, p) for p in exclude
            ):
                yield name

    def selection(self, key, include, exclude, suffix=".parquet", *, url_names=False):
        eligible = named = False
        for name in self.selected_names(key, include, exclude, url_names=url_names):
            eligible = True
            named |= name.lower().endswith(suffix)
        return eligible, named

    def close(self):
        if self.db:
            self.db.close()


def source_identity(row):
    return digest(canonical({k: v for k, v in row.items() if k != "mark"}))


def file_source(path, limits):
    directory = Path(path).expanduser().absolute()
    markers = [
        name
        for name in ("browser-files.json", "archive-files.json", "files.sqlite3")
        if (directory / name).exists()
    ]
    if len(markers) > 1:
        raise ValueError("Ambiguous acquired file source")
    if (directory / "archive-files.json").exists():
        from .archive_source import ArchiveFileSource

        return ArchiveFileSource(directory, limits)
    if (directory / "browser-files.json").exists():
        if (directory / "files.sqlite3").exists():
            raise ValueError("Ambiguous browser/file-queue source")
        from .browser_file_source import BrowserFileSource

        return BrowserFileSource(directory, limits)
    return FileSource(path, limits)
