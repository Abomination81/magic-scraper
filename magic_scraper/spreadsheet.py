"""Durable acquired spreadsheet cells, component indexes and package inventory."""

import json
import sqlite3
import time
import zipfile
from contextlib import ExitStack
from pathlib import Path
from filelock import FileLock, Timeout as LockTimeout
from .artifacts import atomic_write
from .batch import no_symlink
from .batch_spec import digest
from .dataset_source import bounded_json, decode, file_mark
from .file_batch import FileStore, export_jsonl
from .file_source import file_source, source_identity
from .models import utcnow
from .spreadsheet_archive import Archive
from .spreadsheet_reader import workbook_items
from .spreadsheet_spec import SpreadsheetProblem, SpreadsheetRequest, named_spreadsheet
from .spreadsheet_state import EMPTY, checkpoint_rows, envelope, resolve_cells


class SpreadsheetJob:
    def __init__(self, request, directory):
        self.request = request
        self.directory = Path(directory).expanduser().absolute()
        self.source = file_source(request.source_dir, request)
        self.store = None
        self.added = self.added_cells = self.replayed = self.output_bytes = 0
        self.reason = ""
        self.started = self.validation_started = time.monotonic()

    def tick(self, validation=False):
        elapsed = time.monotonic() - (self.validation_started if validation else self.started)
        if elapsed > (self.request.max_validation_seconds if validation else self.request.max_seconds):
            if validation:
                raise ValueError("Spreadsheet validation time bound exceeded")
            raise SpreadsheetProblem("extraction_time_budget")

    def initialize(self):
        db, req = self.store.db, self.request
        db.executescript("""
        CREATE TABLE IF NOT EXISTS sources(id TEXT PRIMARY KEY,body TEXT NOT NULL,seal TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS streams(source TEXT PRIMARY KEY REFERENCES sources(id),
          next_item INTEGER NOT NULL DEFAULT 0,chain TEXT NOT NULL,complete INTEGER NOT NULL DEFAULT 0,issue TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS items(source TEXT NOT NULL REFERENCES streams(source),ordinal INTEGER NOT NULL,
          kind TEXT NOT NULL,body TEXT NOT NULL,hash TEXT NOT NULL,bytes INTEGER NOT NULL,
          part TEXT NOT NULL,ref_index INTEGER,sheet INTEGER,address TEXT,PRIMARY KEY(source,ordinal));
        CREATE UNIQUE INDEX IF NOT EXISTS component_identity ON items(source,kind,ref_index) WHERE ref_index IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS cell_identity ON items(source,sheet,address) WHERE kind='cell';
        CREATE INDEX IF NOT EXISTS item_kind ON items(source,kind,ordinal);
        """)
        identity = {"codec": 1, "source_dir": str(self.source.path), "request": req.identity()}
        existing = self.store.get("identity")
        if existing and existing != identity:
            raise ValueError("Spreadsheet source/selection contract changed; use a new output directory")
        self.source.open()
        self.source.prepare()
        count = selected = 0
        with db:
            for row in self.source.files(observed_type=True):
                self.tick(True)
                count += 1
                eligible, named = self.source.selection(
                    row["id"],
                    req.include,
                    req.exclude,
                    suffix=(".xlsx", ".xlsm", ".xltx", ".xltm"),
                    url_names=True,
                )
                row["selected"] = eligible and (
                    named
                    or named_spreadsheet(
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
                        raise ValueError("Acquired spreadsheet source changed")
                else:
                    db.execute("INSERT INTO sources VALUES (?,?,?)", (row["id"], body, seal))
                    if row["selected"]:
                        db.execute("INSERT INTO streams(source,chain) VALUES (?,?)", (row["id"], EMPTY))
            if (
                db.execute("SELECT count(*) FROM sources").fetchone()[0] != count
                or db.execute("SELECT count(*) FROM streams").fetchone()[0] != selected
            ):
                raise ValueError("Spreadsheet source inventory changed")
            if not selected:
                raise ValueError("No selected OOXML spreadsheet files")
            self.store.set("identity", identity)
            associations = self.source.report["artifacts"]["associations"]
            if existing and self.store.get("associations") != associations:
                raise ValueError("Spreadsheet source associations changed")
            self.store.set("associations", associations)
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Spreadsheet checkpoint references corrupt")
        for key, body, seal in db.execute("SELECT id,body,seal FROM sources ORDER BY id"):
            value = decode(body)
            if value["id"] != key or source_identity(value) != seal:
                raise ValueError("Spreadsheet source seal corrupt")
            if (
                bool(db.execute("SELECT 1 FROM streams WHERE source=?", (key,)).fetchone())
                != value["selected"]
            ):
                raise ValueError("Spreadsheet source selection corrupt")
        for _ in checkpoint_rows(db, req.max_record_bytes, lambda: self.tick(True)):
            pass
        self.output_bytes = db.execute("SELECT coalesce(sum(bytes),0) FROM items").fetchone()[0]
        if self.output_bytes > req.max_output_bytes:
            raise ValueError("Existing spreadsheet records exceed output limit")

    def extract_file(self, source):
        db, req, key = self.store.db, self.request, source["id"]
        path = Path(source["file"])
        if list(file_mark(path)) != source["file_mark"]:
            raise ValueError("Spreadsheet source changed after validation")
        saved, chain, complete = db.execute(
            "SELECT next_item,chain,complete FROM streams WHERE source=?", (key,)
        ).fetchone()
        old = iter(db.execute("SELECT body FROM items WHERE source=? ORDER BY ordinal", (key,)))
        pending, pending_bytes, pending_cells, seen = [], 0, 0, 0

        def flush():
            nonlocal pending_bytes, pending_cells
            if not pending:
                return
            if list(file_mark(path)) != source["file_mark"]:
                raise ValueError("Spreadsheet source changed during extraction")
            try:
                with db:
                    db.executemany("INSERT INTO items VALUES (?,?,?,?,?,?,?,?,?,?)", pending)
                    db.execute(
                        "UPDATE streams SET next_item=?,chain=?,issue='' WHERE source=?",
                        (pending[-1][1], chain, key),
                    )
            except sqlite3.IntegrityError as exc:
                pending.clear()
                pending_bytes = pending_cells = 0
                raise SpreadsheetProblem("duplicate_cell_or_component") from exc
            self.added += len(pending)
            self.added_cells += pending_cells
            self.output_bytes += pending_bytes
            pending.clear()
            pending_bytes = pending_cells = 0

        with db:
            db.execute("UPDATE streams SET issue='' WHERE source=?", (key,))
        try:
            with Archive(path, req, lambda: self.tick(seen < saved or bool(complete))) as archive:
                stream = iter(workbook_items(archive, req))
                exhausted = False
                while not exhausted:
                    batch, problem, estimated = [], None, 0
                    try:
                        for _ in range(req.batch_items):
                            raw_item = next(stream)
                            # Bound queued trees before resolving shared strings and serializing envelopes.
                            try:
                                estimate = len(bounded_json(raw_item, req.max_record_bytes).encode())
                            except ValueError as exc:
                                raise SpreadsheetProblem("record_byte_budget") from exc
                            batch.append(raw_item)
                            estimated += estimate
                            if estimated >= req.max_batch_bytes:
                                break
                    except StopIteration:
                        exhausted = True
                    except SpreadsheetProblem as exc:
                        problem = exc
                    resolve = resolve_cells(db, key, batch, req.max_metadata_bytes, req.max_batch_bytes)
                    for raw_item in batch:
                        seen += 1
                        raw_item = resolve(raw_item)
                        value = envelope(key, seen, raw_item)
                        try:
                            raw = bounded_json(
                                value,
                                min(
                                    req.max_record_bytes - 1,
                                    req.max_metadata_bytes
                                    if raw_item["kind"] != "cell"
                                    else req.max_record_bytes - 1,
                                ),
                            )
                        except ValueError as exc:
                            raise SpreadsheetProblem("record_byte_budget") from exc
                        if seen <= saved:
                            previous = next(old, None)
                            if previous is None or previous[0] != raw:
                                raise ValueError("Spreadsheet committed prefix differs from original source")
                            self.replayed += 1
                            continue
                        if complete:
                            raise ValueError("Completed spreadsheet source has additional items")
                        is_cell = raw_item["kind"] == "cell"
                        if self.added + len(pending) >= req.max_items_per_run:
                            raise SpreadsheetProblem("item_budget")
                        if is_cell and self.added_cells + pending_cells >= req.max_cells_per_run:
                            raise SpreadsheetProblem("cell_budget")
                        size = len(raw.encode()) + 1
                        if self.output_bytes + pending_bytes + size > req.max_output_bytes:
                            raise SpreadsheetProblem("output_byte_budget")
                        if size > req.max_batch_bytes:
                            raise SpreadsheetProblem("batch_byte_budget")
                        if pending and pending_bytes + size > req.max_batch_bytes:
                            flush()
                        hashed = digest(raw)
                        chain = digest(chain + hashed)
                        pending.append(
                            (
                                key,
                                seen,
                                raw_item["kind"],
                                raw,
                                hashed,
                                size,
                                raw_item["part"],
                                raw_item["ref_index"],
                                raw_item["sheet"],
                                raw_item["address"],
                            )
                        )
                        pending_bytes += size
                        pending_cells += is_cell
                    flush()
                    if problem:
                        raise problem
                if seen < saved or next(old, None) is not None:
                    raise ValueError("Spreadsheet source ended before committed items")
                with db:
                    db.execute("UPDATE streams SET complete=1,issue='' WHERE source=?", (key,))
        except SpreadsheetProblem:
            flush()
            raise
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError) as exc:
            flush()
            raise SpreadsheetProblem("invalid_or_unsupported_zip") from exc
        if list(file_mark(path)) != source["file_mark"]:
            raise ValueError("Spreadsheet source changed during extraction")

    def extract(self):
        self.started = time.monotonic()
        for key, body in self.store.db.execute("SELECT id,body FROM sources ORDER BY id"):
            source = decode(body)
            if not source["selected"]:
                continue
            try:
                self.extract_file(source)
            except SpreadsheetProblem as exc:
                reason = str(exc)
                with self.store.db:
                    self.store.db.execute("UPDATE streams SET issue=? WHERE source=?", (reason, key))
                self.reason = self.reason or reason
                if reason in {"item_budget", "cell_budget", "output_byte_budget", "extraction_time_budget"}:
                    break

    def report(self):
        db = self.store.db
        self.source.prepare()
        for (body,) in db.execute("SELECT body FROM sources ORDER BY id"):
            value = decode(body)
            if list(file_mark(Path(value["file"]))) != value["file_mark"]:
                raise ValueError("Spreadsheet source changed during run")
        files, done, items, issues = db.execute(
            "SELECT count(*),sum(complete),sum(next_item),sum(issue!='') FROM streams"
        ).fetchone()
        cells = db.execute("SELECT count(*) FROM items WHERE kind='cell'").fetchone()[0]
        accepted = files == done and not issues and not self.reason
        artifacts = {}
        for name, filename, query in [
            ("dataset", "records", "SELECT body FROM items WHERE kind='cell' ORDER BY source,ordinal"),
            ("metadata", "metadata", "SELECT body FROM items WHERE kind!='cell' ORDER BY source,ordinal"),
            ("items", "items", "SELECT body FROM items ORDER BY source,ordinal"),
            ("sources", "sources", "SELECT body FROM sources ORDER BY id"),
        ]:
            artifacts[name] = export_jsonl(
                self.directory / (filename + ".jsonl"), (decode(raw) for (raw,) in db.execute(query))
            )
        artifacts["associations"] = export_jsonl(
            self.directory / "associations.jsonl", self.source.associations()
        )
        artifacts["checkpoint"] = str(self.directory / "spreadsheet.sqlite3")
        result = dict(
            schema_version=1,
            status="complete" if accepted else "partial",
            accepted=accepted,
            reason=self.reason,
            rows=cells,
            cells=cells,
            items=items,
            items_added_this_run=self.added,
            cells_added_this_run=self.added_cells,
            items_replayed_this_run=self.replayed,
            files=files,
            completed_files=done,
            unresolved_files=issues,
            item_bytes=self.output_bytes,
            coverage="selected_sparse_worksheet_cells_plus_package_component_and_metadata_inventory",
            source_scope="verified_acquired_archives; original parts retained; no upstream completeness or Excel rendering claim",
            artifacts=artifacts,
            updated_at=utcnow(),
        )
        no_symlink(self.directory / "report.json")
        atomic_write(self.directory / "report.json", json.dumps(result, indent=2))
        with db:
            self.store.set("report", result)
        return result

    def run(self):
        no_symlink(self.directory)
        if self.directory == self.source.path or self.directory in self.source.path.parents:
            raise ValueError("Spreadsheet output must not replace its source")
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        source_lock = self.source.path / (
            "ui.lock" if (self.source.path / "ui.sqlite3").exists() else "files.lock"
        )
        try:
            with ExitStack() as stack:
                for path in sorted((self.directory / "spreadsheet.lock", source_lock)):
                    no_symlink(path)
                    stack.enter_context(FileLock(path, timeout=0))
                if not (self.directory / "spreadsheet.sqlite3").exists() and any(
                    p.name != "spreadsheet.lock" for p in self.directory.iterdir()
                ):
                    raise ValueError("Choose an empty spreadsheet output directory")
                self.store = FileStore(self.directory, "spreadsheet")
                self.initialize()
                self.extract()
                return self.report()
        except LockTimeout:
            return {
                "status": "busy",
                "accepted": False,
                "reason": "Source or spreadsheet extraction is in use",
            }
        finally:
            if self.store:
                self.store.close()
            self.source.close()


def extract_spreadsheets(request: SpreadsheetRequest, output):
    return SpreadsheetJob(request, output).run()
