"""Read-only verified archive payloads for existing local file extractors."""

import fnmatch
import hashlib
import sqlite3
import time
from pathlib import Path
from .archive_state import associations, files, rows, sources, validate_members, verify_payload
from .batch import no_symlink
from .batch_spec import read_json
from .dataset_source import decode, file_mark
from .file_source import source_identity


class ArchiveFileSource:
    def __init__(self, path, limits):
        self.path = Path(path).expanduser().absolute()
        self.limits = limits
        self.db = None
        self.started = time.monotonic()
        no_symlink(self.path)
        for name in (
            "archive-files.json",
            "archive.sqlite3",
            "archive.sqlite3-wal",
            "archive.sqlite3-shm",
            "files.lock",
            "report.json",
            "sources.jsonl",
            "source-associations.jsonl",
            "associations.jsonl",
            "files.jsonl",
            "members.jsonl",
            "payloads",
        ):
            no_symlink(self.path / name)
        self.marks = []

    def tick(self):
        if time.monotonic() - self.started > self.limits.max_validation_seconds:
            raise ValueError("Archive source validation time bound exceeded")

    def verify_export(self, name, expected=None):
        filename = "source-associations" if name == "source_associations" else name
        path = self.path / (filename + ".jsonl")
        mark = file_mark(path)
        receipt = self.report["artifacts"][name]
        hashed = hashlib.sha256()
        size = count = 0
        expected = iter(expected) if expected is not None else None
        with path.open("rb") as stream:
            while raw := stream.readline(self.limits.max_metadata_bytes + 1):
                self.tick()
                if len(raw) > self.limits.max_metadata_bytes:
                    raise ValueError("Archive source metadata exceeds bound")
                row = decode(raw)
                if expected is not None and next(expected, None) != row:
                    raise ValueError("Archive catalog disagrees with checkpoint: " + name)
                hashed.update(raw)
                size += len(raw)
                count += 1
        if expected is not None and next(expected, None) is not None:
            raise ValueError("Archive catalog is incomplete: " + name)
        if (size, count, hashed.hexdigest()) != (
            receipt["bytes"],
            receipt["rows"],
            receipt["sha256"],
        ) or file_mark(path) != mark:
            raise ValueError("Archive catalog receipt mismatch: " + name)
        self.marks.append((path, mark))

    def open(self):
        marker = self.path / "archive-files.json"
        self.marks.append((marker, file_mark(marker)))
        if read_json(marker, 4096)[0] != {"schema_version": 1, "kind": "archive_files"}:
            raise ValueError("Archive source marker corrupt")
        checkpoint = self.path / "archive.sqlite3"
        self.db = sqlite3.connect(checkpoint.as_uri() + "?mode=ro", uri=True)
        db = self.db
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA cache_size=-4096")
        db.execute("BEGIN")
        if (
            db.execute("PRAGMA quick_check").fetchone()[0] != "ok"
            or db.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ValueError("Archive source checkpoint corrupt")
        self.marks.append((self.path / "report.json", file_mark(self.path / "report.json")))
        self.report = read_json(self.path / "report.json")[0]
        saved = db.execute("SELECT value FROM meta WHERE key='report'").fetchone()
        if not saved or decode(saved[0]) != self.report or not self.report.get("accepted"):
            raise ValueError("Archive source is incomplete or its report changed")
        count = validate_members(db, self.limits, self.tick)
        states = dict(db.execute("SELECT status,count(*) FROM members GROUP BY status"))
        inventory = db.execute(
            "SELECT count(*),coalesce(sum(inventoried),0),coalesce(sum(issue!=''),0) FROM archives"
        ).fetchone()
        if states.get("pending") or states.get("failed") or inventory[0] != inventory[1] or inventory[2]:
            raise ValueError("Archive source has unresolved members")
        if (count, states, inventory) != (
            self.report["members"],
            self.report["states"],
            (self.report["archives"], self.report["inventoried_archives"], self.report["archive_issues"]),
        ):
            raise ValueError("Archive source report counts changed")
        unique = db.execute("SELECT count(DISTINCT sha) FROM members WHERE status='complete'").fetchone()[0]
        if unique != self.report["unique_payloads"] or unique > self.limits.max_files:
            raise ValueError("Archive source file count changed or exceeds bound")
        total = 0
        if db.execute(
            "SELECT 1 FROM sources WHERE length(CAST(body AS BLOB))>? LIMIT 1",
            (self.limits.max_metadata_bytes,),
        ).fetchone():
            raise ValueError("Archive source ancestry metadata exceeds bound")
        for key, body, hashed in db.execute("SELECT id,body,seal FROM sources ORDER BY id"):
            self.tick()
            value = decode(body)
            if value["id"] != key or source_identity(value) != hashed:
                raise ValueError("Archive source ancestry seal corrupt")
            total += value["bytes"]
            if total > self.limits.max_input_bytes:
                raise ValueError("Archive ancestor bytes exceed source input bound")
            mark = verify_payload(Path(value["file"]), value["sha256"], value["bytes"], self.tick)
            self.marks.append((Path(value["file"]), mark))
        self.ancestor_bytes = total
        for name, expected in [
            ("members", rows(db)),
            ("files", files(db, self.path)),
            ("associations", associations(db, self.path)),
            ("sources", sources(db)),
            ("source_associations", None),
        ]:
            self.verify_export(name, expected)
        self.prepare()

    def prepare(self):
        for path, mark in self.marks:
            self.tick()
            if file_mark(path) != mark:
                raise ValueError("Archive source changed during use")

    def associations(self):
        yield from associations(self.db, self.path)

    def files(self, *, observed_type=False):
        total = self.ancestor_bytes
        for row in files(self.db, self.path):
            value = row["result"]
            path = Path(row["file"])
            total += value["bytes"]
            if total > self.limits.max_input_bytes:
                raise ValueError("Archive payloads exceed source input bound")
            mark = verify_payload(path, value["sha256"], value["bytes"], self.tick)
            with path.open("rb") as stream:
                magic = stream.read(4).hex()
            yield dict(
                id=row["task"],
                file=str(path),
                name=row["item"]["name"],
                sha256=value["sha256"],
                bytes=value["bytes"],
                item=row["item"],
                magic=magic,
                mark=mark,
            )
        self.prepare()

    def selected_names(self, key, include, exclude, *, url_names=False):
        for (raw,) in self.db.execute(
            "SELECT body FROM members WHERE status='complete' AND sha=? ORDER BY source,ordinal", (key,)
        ):
            self.tick()
            name = decode(raw)["name"]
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
