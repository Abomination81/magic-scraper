"""Resumable declared JSON documents and arrays with faithful values and lineage."""

import json
import time
from contextlib import ExitStack
from pathlib import Path
from filelock import FileLock, Timeout as LockTimeout
from .artifacts import atomic_write
from .batch import no_symlink
from .batch_spec import digest
from .dataset_source import bounded_json, decode, file_mark
from .file_batch import FileStore, export_jsonl
from .file_source import file_source, source_identity
from .jsondoc_reader import Reader
from .jsondoc_spec import JSONDocumentProblem, JSONDocumentRequest, named_jsondocument
from .jsondoc_state import EMPTY, checkpoint_items
from .manifest_links import ManifestResolver, initialize_index, references
from .models import utcnow


class JSONDocumentJob:
    def __init__(self, request, directory):
        self.request = request
        self.directory = Path(directory).expanduser().absolute()
        self.source = file_source(request.source_dir, request)
        self.store = None
        self.added = self.added_items = self.replayed = self.output_bytes = 0
        self.started = self.validation_started = time.monotonic()
        self.reason = ""

    def tick(self, validation=False):
        if time.monotonic() - (self.validation_started if validation else self.started) > (
            self.request.max_validation_seconds if validation else self.request.max_seconds
        ):
            if validation:
                raise ValueError("JSON document validation time bound exceeded")
            raise JSONDocumentProblem("json_extraction_time_budget")

    def initialize(self):
        db, req = self.store.db, self.request
        db.executescript("""
          CREATE TABLE IF NOT EXISTS sources(id TEXT PRIMARY KEY,body TEXT NOT NULL,seal TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS streams(source TEXT PRIMARY KEY REFERENCES sources(id),next_item INTEGER NOT NULL DEFAULT 0,
            chain TEXT NOT NULL,complete INTEGER NOT NULL DEFAULT 0,issue TEXT NOT NULL DEFAULT '', framing TEXT NOT NULL DEFAULT '',framing_hash TEXT NOT NULL DEFAULT '');
          CREATE TABLE IF NOT EXISTS items(source TEXT NOT NULL REFERENCES streams(source),ordinal INTEGER NOT NULL,
            kind TEXT NOT NULL,body TEXT NOT NULL,hash TEXT NOT NULL,bytes INTEGER NOT NULL,PRIMARY KEY(source,ordinal));
          CREATE INDEX IF NOT EXISTS jsonl_kind ON items(kind,source,ordinal);
        """)
        identity = dict(codec=1, source_dir=str(self.source.path), request=req.identity())
        existing = self.store.get("identity")
        if existing and existing != identity:
            raise ValueError("JSON document source/parser contract changed; use a new directory")
        if db.execute(
            "SELECT 1 FROM sources WHERE length(CAST(body AS BLOB))>? LIMIT 1", (req.max_metadata_bytes,)
        ).fetchone():
            raise ValueError("JSON document source metadata exceeds bound")
        self.source.open()
        self.source.prepare()
        count = selected = 0
        with db:
            for row in self.source.files(observed_type=True):
                self.tick(True)
                count += 1
                eligible, named = self.source.selection(
                    row["id"], req.include, req.exclude, suffix=(".json", ".geojson"), url_names=True
                )
                row["selected"] = eligible and (
                    named
                    or named_jsondocument(
                        row["name"], row["item"].get("content_type") or row.get("observed_content_type", "")
                    )
                    or req.include != ["*"]
                )
                row["file_mark"] = row.pop("mark")
                selected += row["selected"]
                body, seal = bounded_json(row, req.max_metadata_bytes), source_identity(row)
                if existing:
                    if db.execute("SELECT body,seal FROM sources WHERE id=?", (row["id"],)).fetchone() != (
                        body,
                        seal,
                    ):
                        raise ValueError("Acquired JSON document source changed")
                else:
                    db.execute("INSERT INTO sources VALUES(?,?,?)", (row["id"], body, seal))
                    if row["selected"]:
                        db.execute("INSERT INTO streams(source,chain) VALUES(?,?)", (row["id"], EMPTY))
            if (
                db.execute("SELECT count(*) FROM sources").fetchone()[0] != count
                or db.execute("SELECT count(*) FROM streams").fetchone()[0] != selected
            ):
                raise ValueError("JSON document source inventory changed")
            if not selected:
                raise ValueError(
                    "No selected JSON document files; use explicit include patterns for unusually named exports"
                )
            parent = self.source.report["artifacts"]["associations"]
            if existing and self.store.get("associations") != parent:
                raise ValueError("JSON document parent associations changed")
            receipt = initialize_index(db, self.source, req, lambda: self.tick(True), bool(existing))
            if existing and self.store.get("manifest_index") != receipt:
                raise ValueError("JSON document observed member index changed")
            self.store.set("manifest_index", receipt)
            self.store.set("identity", identity)
            self.store.set("associations", parent)
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("JSON document checkpoint references corrupt")
        for key, body, seal in db.execute("SELECT id,body,seal FROM sources ORDER BY id"):
            value = decode(body)
            if (
                value["id"] != key
                or source_identity(value) != seal
                or bool(db.execute("SELECT 1 FROM streams WHERE source=?", (key,)).fetchone())
                != value["selected"]
            ):
                raise ValueError("JSON document source seal or selection corrupt")
        for _ in checkpoint_items(db, req, lambda: self.tick(True)):
            pass
        self.output_bytes = db.execute("SELECT coalesce(sum(bytes),0) FROM items").fetchone()[0]
        if self.output_bytes > req.max_output_bytes:
            raise ValueError("Existing JSON document records exceed output limit")

    def extract_file(self, source):
        db, req, key = self.store.db, self.request, source["id"]
        path = Path(source["file"])
        if list(file_mark(path)) != source["file_mark"]:
            raise ValueError("JSON document source changed after validation")
        saved, chain, complete, framing, framing_hash = db.execute(
            "SELECT next_item,chain,complete,framing,framing_hash FROM streams WHERE source=?", (key,)
        ).fetchone()
        resolver = ManifestResolver(db, req, lambda: self.tick(seen < saved or bool(complete)))
        aliases = resolver.aliases(key)
        old = iter(db.execute("SELECT body FROM items WHERE source=? ORDER BY ordinal", (key,)))
        pending, estimated, seen = [], 0, 0

        def flush():
            nonlocal estimated, chain
            if not pending:
                return
            try:
                resolver.resolve(pending, aliases)
            except JSONDocumentProblem:
                pending.clear()
                estimated = 0
                raise
            writes, size, write_rows = [], 0, 0

            def commit():
                nonlocal size, write_rows
                if not writes:
                    return
                if list(file_mark(path)) != source["file_mark"]:
                    raise ValueError("JSON document source changed during extraction")
                with db:
                    db.executemany("INSERT INTO items VALUES(?,?,?,?,?,?)", writes)
                    db.execute(
                        "UPDATE streams SET next_item=?,chain=?,issue='' WHERE source=?",
                        (writes[-1][1], chain, key),
                    )
                self.added += sum(r[2] == "json" for r in writes)
                self.added_items += len(writes)
                self.output_bytes += size
                writes.clear()
                size = 0
                write_rows = 0

            try:
                for value in pending:
                    ordinal, kind = value["_source"]["item"], value["_source"]["kind"]
                    try:
                        raw = bounded_json(value, req.max_record_bytes - 1)
                    except ValueError as exc:
                        raise JSONDocumentProblem("json_record_byte_budget") from exc
                    if ordinal <= saved:
                        if next(old, None) != (raw,):
                            raise ValueError("JSON document committed prefix differs from original source")
                        self.replayed += 1
                        continue
                    if complete:
                        raise ValueError("Completed JSON document source has additional items")
                    if kind == "json" and self.added + write_rows >= req.max_rows_per_run:
                        raise JSONDocumentProblem("json_row_budget")
                    n = len(raw.encode()) + 1
                    if self.output_bytes + size + n > req.max_output_bytes:
                        raise JSONDocumentProblem("json_output_byte_budget")
                    if n > req.max_batch_bytes:
                        raise JSONDocumentProblem("json_batch_byte_budget")
                    if writes and size + n > req.max_batch_bytes:
                        commit()
                    hashed = digest(raw)
                    chain = digest(chain + hashed)
                    writes.append((key, ordinal, kind, raw, hashed, n))
                    write_rows += kind == "json"
                    size += n
                commit()
            except JSONDocumentProblem:
                commit()
                raise
            finally:
                pending.clear()
                estimated = 0

        try:
            with path.open("rb") as stream:
                reader = Reader(stream, key, req, lambda: self.tick(seen < saved or bool(complete)))
                for value in reader:
                    seen += 1
                    try:
                        estimate = len(bounded_json(value, req.max_record_bytes - 1).encode()) + 1
                    except ValueError as exc:
                        raise JSONDocumentProblem("json_record_byte_budget") from exc
                    if pending and (
                        len(pending) >= req.batch_items or estimated + estimate > req.max_batch_bytes
                    ):
                        flush()
                    pending.append(value)
                    estimated += estimate
            flush()
            if seen < saved or next(old, None) is not None:
                raise ValueError("JSON document ended before committed items")
            receipt = reader.receipt
            if (
                receipt is None
                or receipt["bytes"] != source["bytes"]
                or receipt["sha256"] != source["sha256"]
            ):
                raise ValueError("JSON document bytes changed during extraction")
            body = bounded_json(receipt, req.max_metadata_bytes)
            if complete and (body, digest(body)) != (framing, framing_hash):
                raise ValueError("JSON document framing differs from completed receipt")
            with db:
                db.execute(
                    "UPDATE streams SET complete=1,issue='',framing=?,framing_hash=? WHERE source=?",
                    (body, digest(body), key),
                )
        except JSONDocumentProblem:
            flush()
            raise
        if list(file_mark(path)) != source["file_mark"]:
            raise ValueError("JSON document source changed during extraction")

    def extract(self):
        self.started = time.monotonic()
        for (body,) in self.store.db.execute("SELECT body FROM sources ORDER BY id"):
            source = decode(body)
            if not source["selected"]:
                continue
            try:
                self.extract_file(source)
            except JSONDocumentProblem as exc:
                reason = str(exc)
                with self.store.db:
                    self.store.db.execute("UPDATE streams SET issue=? WHERE source=?", (reason, source["id"]))
                self.reason = self.reason or reason
                if reason in {
                    "json_row_budget",
                    "json_output_byte_budget",
                    "json_extraction_time_budget",
                }:
                    break

    def report(self):
        db = self.store.db
        self.source.prepare()
        for (body,) in db.execute("SELECT body FROM sources ORDER BY id"):
            value = decode(body)
            if list(file_mark(Path(value["file"]))) != value["file_mark"]:
                raise ValueError("JSON document source changed during run")
        files, done, items, issues = db.execute(
            "SELECT count(*),sum(complete),sum(next_item),sum(issue!='') FROM streams"
        ).fetchone()
        rows = db.execute("SELECT count(*) FROM items WHERE kind='json'").fetchone()[0]
        refs = dict(
            db.execute(
                "SELECT json_extract(j.value,'$.status'),count(*) FROM items l,json_each(l.body,'$.file_references') j GROUP BY 1"
            )
        )
        if self.request.require_records and not rows:
            self.reason = self.reason or "no_json_records"
        if self.request.require_manifest_matches and refs.get("unresolved"):
            self.reason = self.reason or "manifest_references_unresolved"
        accepted = files == done and not issues and not self.reason
        artifacts = {}
        for name, values in [
            (
                "dataset",
                (
                    decode(b)
                    for (b,) in db.execute("SELECT body FROM items WHERE kind='json' ORDER BY source,ordinal")
                ),
            ),
            ("items", (decode(b) for (b,) in db.execute("SELECT body FROM items ORDER BY source,ordinal"))),
            ("member_links", references(db, self.request.max_record_bytes, table="items")),
            ("sources", (decode(b) for (b,) in db.execute("SELECT body FROM sources ORDER BY id"))),
            ("associations", self.source.associations()),
            (
                "streams",
                (
                    dict(source=k, items=n, complete=bool(c), issue=i, framing=decode(f) if f else None)
                    for k, n, c, i, f in db.execute(
                        "SELECT source,next_item,complete,issue,framing FROM streams ORDER BY source"
                    )
                ),
            ),
        ]:
            filename = "records" if name == "dataset" else "member-links" if name == "member_links" else name
            artifacts[name] = export_jsonl(self.directory / (filename + ".jsonl"), values)
        artifacts["checkpoint"] = str(self.directory / "jsondocuments.sqlite3")
        result = dict(
            schema_version=1,
            status="complete" if accepted else "partial",
            accepted=accepted,
            reason=self.reason,
            rows=rows,
            items=items,
            files=files,
            completed_files=done,
            unresolved_files=issues,
            rows_added_this_run=self.added,
            items_added_this_run=self.added_items,
            items_replayed_this_run=self.replayed,
            record_bytes=self.output_bytes,
            member_references=refs,
            manifest_index=self.store.get("manifest_index"),
            coverage="declared_json_values_with_whole_document_validation",
            source_scope="verified_acquired_bytes; declared_array_pointer; linked_member_inventory_only",
            artifacts=artifacts,
            updated_at=utcnow(),
        )
        atomic_write(self.directory / "report.json", json.dumps(result, indent=2))
        with db:
            self.store.set("report", result)
        return result

    def run(self):
        no_symlink(self.directory)
        if self.directory == self.source.path or self.directory in self.source.path.parents:
            raise ValueError("JSON document output must not replace its source")
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        source_lock = self.source.path / (
            "ui.lock" if (self.source.path / "ui.sqlite3").exists() else "files.lock"
        )
        try:
            with ExitStack() as stack:
                for p in sorted((self.directory / "jsondocuments.lock", source_lock)):
                    no_symlink(p)
                    stack.enter_context(FileLock(p, timeout=0))
                if not (self.directory / "jsondocuments.sqlite3").exists() and any(
                    p.name != "jsondocuments.lock" for p in self.directory.iterdir()
                ):
                    raise ValueError("Choose an empty JSON document output directory")
                no_symlink(self.directory / "report.json")
                self.store = FileStore(self.directory, "jsondocuments")
                self.initialize()
                self.extract()
                return self.report()
        except LockTimeout:
            return dict(status="busy", accepted=False, reason="Source or JSON document extraction is in use")
        finally:
            if self.store:
                self.store.close()
            self.source.close()


def extract_jsondocuments(request: JSONDocumentRequest, output):
    return JSONDocumentJob(request, output).run()
