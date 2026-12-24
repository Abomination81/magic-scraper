"""Durable positional CSV/TSV records from verified acquired file sources."""

import hashlib
import json
import time
from contextlib import ExitStack
from pathlib import Path

from filelock import FileLock, Timeout as LockTimeout

from .artifacts import atomic_write
from .batch import no_symlink
from .batch_spec import digest
from .dataset_source import bounded_json, decode, file_mark
from .delimited_reader import rows as read_rows, settings
from .delimited_spec import DelimitedProblem, DelimitedRequest, named_delimited
from .file_batch import FileStore, export_jsonl
from .file_source import file_source, source_identity
from .models import utcnow
from .recipes import canonical

EMPTY = hashlib.sha256(b"").hexdigest()


def record(key, ordinal, value, start, end, header):
    return {
        "_source": {"file": key, "row_in_file": ordinal + int(header), "line_start": start, "line_end": end},
        "values": value,
        "record": {f"column_{i + 1}": v for i, v in enumerate(value)},
    }


def checkpoint_rows(db, maximum, tick=lambda: None, metadata_maximum=2000000):
    """Stream semantic/hash validation for jobs and downstream dataset consumers."""
    ordinal = 0
    header_mode = db.execute(
        "SELECT substr(value,1,?),length(CAST(value AS BLOB)) FROM meta WHERE key='identity'",
        (metadata_maximum + 1,),
    ).fetchone()
    if not header_mode or header_mode[1] > metadata_maximum:
        raise ValueError("Delimited parser identity missing or oversized")
    identity = decode(header_mode[0])
    if (
        set(identity) != {"codec", "source_dir", "request"}
        or identity["codec"] != 1
        or identity["request"].get("header") not in {"preserve", "first_row"}
    ):
        raise ValueError("Delimited parser identity corrupt")
    first_header = identity["request"]["header"] == "first_row"
    for key, saved, expected_chain, complete, fmt, head, fmt_size, head_size in db.execute(
        "SELECT source,next_row,chain,complete,substr(format,1,1000),substr(header,1,?),"
        "length(CAST(format AS BLOB)),length(CAST(header AS BLOB)) FROM streams ORDER BY source",
        (metadata_maximum + 1,),
    ):
        if (fmt_size or 0) > 1000 or (head_size or 0) > metadata_maximum:
            raise ValueError("Delimited format/header metadata exceeds bound")
        if saved < 0 or complete not in (0, 1) or (saved or complete) and fmt is None:
            raise ValueError("Delimited cursor/format corrupt")
        if fmt is not None:
            value = decode(fmt)
            if (
                not isinstance(value, dict)
                or set(value) != {"encoding", "delimiter"}
                or value["delimiter"] not in {",", "\t", ";", "|"}
                or value["encoding"] == "auto"
                or DelimitedRequest.known_encoding(value["encoding"]) != value["encoding"]
            ):
                raise ValueError("Delimited observed format corrupt")
            if (
                identity["request"]["delimiter"] != "auto"
                and value["delimiter"] != identity["request"]["delimiter"]
            ):
                raise ValueError("Delimited observed delimiter differs from parser contract")
        if head is not None and len(head.encode()) > metadata_maximum:
            raise ValueError("Delimited header metadata exceeds bound")
        header = decode(head) if head is not None else None
        last_line = 0
        if header is not None:
            if (
                not first_header
                or set(header) != {"values", "line_start", "line_end"}
                or header["line_start"] != 1
                or header["line_end"] < 1
                or not isinstance(header["values"], list)
                or any(not isinstance(v, str) for v in header["values"])
            ):
                raise ValueError("Delimited header provenance corrupt")
            last_line = header["line_end"]
        elif first_header and (saved or complete):
            raise ValueError("Delimited header missing")
        seen, chain = 0, EMPTY
        for number, raw, hashed, size, actual in db.execute(
            "SELECT ordinal,substr(body,1,?),hash,bytes,length(CAST(body AS BLOB)) FROM records WHERE source=? ORDER BY ordinal",
            (maximum + 1, key),
        ):
            tick()
            seen += 1
            ordinal += 1
            if (
                number != seen
                or actual + 1 != size
                or size > maximum
                or digest(raw) != hashed
                or len(raw.encode()) + 1 != size
            ):
                raise ValueError("Delimited record hash/position corrupt")
            value = decode(raw)
            location = value.get("_source", {})
            values = value.get("values")
            if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
                raise ValueError("Delimited values must remain ordered strings")
            start, end = location.get("line_start"), location.get("line_end")
            if (
                not isinstance(start, int)
                or not isinstance(end, int)
                or start != last_line + 1
                or end < start
                or value != record(key, seen, values, start, end, first_header)
            ):
                raise ValueError("Delimited record provenance or positional mapping corrupt")
            last_line = end
            chain = digest(chain + hashed)
            yield ordinal, hashed
        if seen != saved or chain != expected_chain:
            raise ValueError("Delimited row count/chain corrupt")


class DelimitedJob:
    def __init__(self, request, directory):
        self.request = request
        self.directory = Path(directory).expanduser().absolute()
        self.source = file_source(request.source_dir, request)
        self.store = None
        self.added = self.replayed = self.output_bytes = 0
        self.reason = ""
        self.started = self.validation_started = time.monotonic()

    def tick(self, validation=False):
        elapsed = time.monotonic() - (self.validation_started if validation else self.started)
        if elapsed > (self.request.max_validation_seconds if validation else self.request.max_seconds):
            if validation:
                raise ValueError("Delimited validation time bound exceeded")
            raise DelimitedProblem("extraction_time_budget")

    def initialize(self):
        db, req = self.store.db, self.request
        db.executescript("""
          CREATE TABLE IF NOT EXISTS sources(id TEXT PRIMARY KEY,body TEXT NOT NULL,seal TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS streams(source TEXT PRIMARY KEY REFERENCES sources(id),
            format TEXT,header TEXT,next_row INTEGER NOT NULL DEFAULT 0,chain TEXT NOT NULL,
            complete INTEGER NOT NULL DEFAULT 0,issue TEXT NOT NULL DEFAULT '');
          CREATE TABLE IF NOT EXISTS records(source TEXT NOT NULL REFERENCES streams(source),
            ordinal INTEGER NOT NULL,body TEXT NOT NULL,hash TEXT NOT NULL,bytes INTEGER NOT NULL,
            PRIMARY KEY(source,ordinal));
        """)
        identity = {
            "codec": 1,
            "source_dir": str(self.source.path),
            "request": {
                k: v
                for k, v in req.model_dump().items()
                if not k.startswith("max_") and k not in {"source_dir", "batch_rows"}
            },
        }
        existing = self.store.get("identity")
        if existing and existing != identity:
            raise ValueError("Delimited source/parser contract changed; use a new output directory")
        self.source.open()
        self.source.prepare()
        count = selected = 0
        with db:
            for row in self.source.files(observed_type=req.url_names):
                self.tick(True)
                count += 1
                if req.url_names:
                    from .file_source import source_name

                    row["name"] = source_name(row["item"])
                eligible, named = self.source.selection(
                    row["id"],
                    req.include,
                    req.exclude,
                    suffix=(".csv", ".tsv", ".tab"),
                    url_names=req.url_names,
                )
                row["selected"] = eligible and (
                    named
                    or named_delimited(
                        row["name"], row["item"].get("content_type") or row.get("observed_content_type", "")
                    )
                    or req.include != ["*"]
                )
                row["file_mark"] = row.pop("mark")
                selected += row["selected"]
                body, seal = bounded_json(row, req.max_metadata_bytes), source_identity(row)
                previous = db.execute("SELECT body,seal FROM sources WHERE id=?", (row["id"],)).fetchone()
                if existing:
                    if previous != (body, seal):
                        raise ValueError("Acquired delimited source changed")
                else:
                    db.execute("INSERT INTO sources VALUES (?,?,?)", (row["id"], body, seal))
                    if row["selected"]:
                        db.execute("INSERT INTO streams(source,chain) VALUES (?,?)", (row["id"], EMPTY))
            if (
                db.execute("SELECT count(*) FROM sources").fetchone()[0] != count
                or db.execute("SELECT count(*) FROM streams").fetchone()[0] != selected
            ):
                raise ValueError("Delimited source inventory changed")
            if not selected:
                raise ValueError(
                    "No selected delimited files; select explicit include patterns for unnamed text"
                )
            self.store.set("identity", identity)
            associations = self.source.report["artifacts"]["associations"]
            if existing and self.store.get("associations") != associations:
                raise ValueError("Delimited source associations changed")
            self.store.set("associations", associations)
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Delimited checkpoint references corrupt")
        for key, body, seal in db.execute("SELECT id,body,seal FROM sources ORDER BY id"):
            value = decode(body)
            if value["id"] != key or source_identity(value) != seal:
                raise ValueError("Delimited source seal corrupt")
            if (
                bool(db.execute("SELECT 1 FROM streams WHERE source=?", (key,)).fetchone())
                != value["selected"]
            ):
                raise ValueError("Delimited stream selection corrupt")
        for _ in checkpoint_rows(db, req.max_record_bytes, lambda: self.tick(True), req.max_metadata_bytes):
            pass
        self.output_bytes = db.execute("SELECT coalesce(sum(bytes),0) FROM records").fetchone()[0]
        if self.output_bytes > req.max_output_bytes:
            raise ValueError("Existing delimited records exceed output limit")

    def extract_file(self, source):
        db, req, key = self.store.db, self.request, source["id"]
        path = Path(source["file"])
        mark = file_mark(path)
        if list(mark) != source["file_mark"]:
            raise ValueError("Delimited source changed after validation")
        saved, chain, complete, fmt, head = db.execute(
            "SELECT next_row,chain,complete,format,header FROM streams WHERE source=?", (key,)
        ).fetchone()
        current = settings(path, req, lambda: self.tick(True))
        if fmt is not None and decode(fmt) != current:
            raise ValueError("Delimited parser settings changed")
        pending, pending_bytes, seen = [], 0, 0
        old_rows = iter(db.execute("SELECT body FROM records WHERE source=? ORDER BY ordinal", (key,)))

        def flush():
            nonlocal pending_bytes
            if not pending:
                return
            if list(file_mark(path)) != source["file_mark"]:
                raise ValueError("Delimited source changed during extraction")
            with db:
                db.executemany("INSERT INTO records VALUES (?,?,?,?,?)", pending)
                db.execute(
                    "UPDATE streams SET next_row=?,chain=?,issue='' WHERE source=?",
                    (pending[-1][1], chain, key),
                )
            self.added += len(pending)
            self.output_bytes += pending_bytes
            pending.clear()
            pending_bytes = 0

        try:
            with read_rows(path, current, req, lambda: self.tick(seen < saved or complete)) as stream:
                header = None
                if req.header == "first_row":
                    try:
                        values, start, end, _ = next(stream)
                    except StopIteration as exc:
                        raise DelimitedProblem("requested_header_missing") from exc
                    header = {"values": values, "line_start": start, "line_end": end}
                    try:
                        bounded_json(header, req.max_metadata_bytes)
                    except ValueError as exc:
                        raise DelimitedProblem("header_metadata_budget") from exc
                if (
                    head is not None
                    and decode(head) != header
                    or (saved or complete)
                    and req.header == "first_row"
                    and head is None
                ):
                    raise ValueError("Delimited header changed")
                with db:
                    db.execute(
                        "UPDATE streams SET format=?,header=?,issue='' WHERE source=?",
                        (canonical(current), canonical(header) if header is not None else None, key),
                    )
                for values, start, end, _ in stream:
                    seen += 1
                    value = record(key, seen, values, start, end, req.header == "first_row")
                    try:
                        raw = bounded_json(value, req.max_record_bytes - 1)
                    except ValueError as exc:
                        raise DelimitedProblem("record_byte_budget") from exc
                    if seen <= saved:
                        old = next(old_rows, None)
                        if old is None or old[0] != raw:
                            raise ValueError("Delimited committed prefix differs from source records")
                        self.replayed += 1
                        continue
                    if complete:
                        raise ValueError("Completed delimited source has additional rows")
                    if self.added + len(pending) >= req.max_rows_per_run:
                        raise DelimitedProblem("row_budget")
                    size = len(raw.encode()) + 1
                    if self.output_bytes + pending_bytes + size > req.max_output_bytes:
                        raise DelimitedProblem("output_byte_budget")
                    if pending and (
                        len(pending) >= req.batch_rows or pending_bytes + size > req.max_batch_bytes
                    ):
                        flush()
                    if size > req.max_batch_bytes:
                        raise DelimitedProblem("batch_byte_budget")
                    hashed = digest(raw)
                    chain = digest(chain + hashed)
                    pending.append((key, seen, raw, hashed, size))
                    pending_bytes += size
                if seen < saved or next(old_rows, None) is not None:
                    raise ValueError("Delimited source ended before committed rows")
                flush()
                with db:
                    db.execute("UPDATE streams SET complete=1,issue='' WHERE source=?", (key,))
        except DelimitedProblem:
            flush()
            raise
        if file_mark(path) != mark:
            raise ValueError("Delimited source changed during extraction")

    def extract(self):
        self.started = time.monotonic()
        for key, body in self.store.db.execute("SELECT id,body FROM sources ORDER BY id"):
            source = decode(body)
            if not source["selected"]:
                continue
            try:
                self.extract_file(source)
            except DelimitedProblem as exc:
                reason = str(exc)
                with self.store.db:
                    self.store.db.execute("UPDATE streams SET issue=? WHERE source=?", (reason, key))
                self.reason = self.reason or reason
                if reason in {"row_budget", "output_byte_budget", "extraction_time_budget"}:
                    break

    def report(self):
        db = self.store.db
        self.source.prepare()
        for (body,) in db.execute("SELECT body FROM sources ORDER BY id"):
            source = decode(body)
            if list(file_mark(Path(source["file"]))) != source["file_mark"]:
                raise ValueError("Delimited source changed during run")
        files, done, count, issues = db.execute(
            "SELECT count(*),sum(complete),sum(next_row),sum(issue!='') FROM streams"
        ).fetchone()
        accepted = files == done and not issues and not self.reason
        artifacts = {
            "dataset": export_jsonl(
                self.directory / "records.jsonl",
                (decode(raw) for (raw,) in db.execute("SELECT body FROM records ORDER BY source,ordinal")),
            ),
            "sources": export_jsonl(
                self.directory / "sources.jsonl",
                (decode(raw) for (raw,) in db.execute("SELECT body FROM sources ORDER BY id")),
            ),
            "tables": export_jsonl(
                self.directory / "tables.jsonl",
                (
                    {
                        "source": key,
                        "format": decode(fmt) if fmt else None,
                        "header": decode(head) if head else None,
                        "rows": n,
                        "complete": bool(done),
                        "issue": issue,
                    }
                    for key, fmt, head, n, done, issue in db.execute(
                        "SELECT source,format,header,next_row,complete,issue FROM streams ORDER BY source"
                    )
                ),
            ),
            "associations": export_jsonl(self.directory / "associations.jsonl", self.source.associations()),
            "checkpoint": str(self.directory / "delimited.sqlite3"),
        }
        result = {
            "schema_version": 1,
            "status": "complete" if accepted else "partial",
            "accepted": accepted,
            "reason": self.reason,
            "rows": count,
            "rows_added_this_run": self.added,
            "rows_replayed_this_run": self.replayed,
            "files": files,
            "completed_files": done,
            "unresolved_files": issues,
            "record_bytes": self.output_bytes,
            "coverage": "all_logical_records_of_selected_files_under_explicit_positional_parser_contract",
            "source_scope": "verified_acquired_payloads; source dataset completeness is not inferred",
            "artifacts": artifacts,
            "updated_at": utcnow(),
        }
        no_symlink(self.directory / "report.json")
        atomic_write(self.directory / "report.json", json.dumps(result, indent=2))
        with db:
            self.store.set("report", result)
        return result

    def run(self):
        no_symlink(self.directory)
        if self.directory == self.source.path or self.directory in self.source.path.parents:
            raise ValueError("Delimited output must not replace its source")
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        source_lock = self.source.path / (
            "ui.lock" if (self.source.path / "ui.sqlite3").exists() else "files.lock"
        )
        try:
            with ExitStack() as stack:
                for path in sorted((self.directory / "delimited.lock", source_lock)):
                    no_symlink(path)
                    stack.enter_context(FileLock(path, timeout=0))
                if not (self.directory / "delimited.sqlite3").exists() and any(
                    p.name != "delimited.lock" for p in self.directory.iterdir()
                ):
                    raise ValueError("Choose an empty delimited output directory")
                self.store = FileStore(self.directory, "delimited")
                self.initialize()
                self.extract()
                return self.report()
        except LockTimeout:
            return {"status": "busy", "accepted": False, "reason": "Source or delimited extraction is in use"}
        finally:
            if self.store:
                self.store.close()
            self.source.close()


def extract_delimited(request: DelimitedRequest, output):
    return DelimitedJob(request, output).run()
