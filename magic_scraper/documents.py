"""Durable PDF pages and embedded files from verified acquisition queues."""

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

from filelock import FileLock, Timeout as LockTimeout

from .artifacts import atomic_write
from .batch import no_symlink
from .batch_spec import digest, read_json
from .binary_archive import BinaryArchive, validate_references
from .dataset_source import bounded_json, decode, file_mark
from .document_models import model_snapshot
from .file_batch import FileStore, export_jsonl
from .file_source import file_source, source_identity
from .models import utcnow
from .pdf_spec import PDFRequest


class PDFStop(Exception):
    pass


class PDFJob:
    def __init__(self, request, directory):
        self.request = request
        self.directory = Path(directory).expanduser().absolute()
        self.source = file_source(request.source_dir, request)
        self.store = self.archive = None
        self.started = self.validating = time.monotonic()
        self.attempted = self.added = self.inventoried = self.record_bytes = 0
        self.reason = ""

    def tick(self):
        if time.monotonic() - self.validating > self.request.max_validation_seconds:
            raise ValueError("PDF checkpoint validation time bound exceeded")

    @contextmanager
    def worker(self, source, mode, number=0):
        remaining = self.request.max_seconds - (time.monotonic() - self.started)
        if remaining <= 0:
            raise PDFStop("run_time_budget_exhausted")
        timeout = min(remaining, self.request.worker_timeout)
        base = self.directory / ".workers"
        no_symlink(base)
        base.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="unit-", dir=base) as temporary:
            folder = Path(temporary)
            spec = dict(self.request.model_dump(), file=source["file"], mode=mode, number=number)
            request, output, log = folder / "request.json", folder / "result.json", folder / "worker.log"
            atomic_write(request, json.dumps(spec))
            environment = dict(
                os.environ,
                OMP_NUM_THREADS="2",
                OPENBLAS_NUM_THREADS="2",
                MKL_NUM_THREADS="2",
                HF_HUB_OFFLINE="1",
                HF_DATASETS_OFFLINE="1",
                TRANSFORMERS_OFFLINE="1",
            )
            with log.open("wb") as stream:
                process = subprocess.Popen(
                    [sys.executable, "-m", "magic_scraper.pdf_worker", str(request), str(output)],
                    stdout=stream,
                    stderr=stream,
                    env=environment,
                    start_new_session=True,
                )
                start = time.monotonic()
                try:
                    while process.poll() is None:
                        if time.monotonic() - start >= timeout:
                            if remaining <= self.request.worker_timeout:
                                raise PDFStop("run_time_budget_exhausted")
                            raise ValueError("worker_timeout")
                        if log.stat().st_size > 1_000_000:
                            raise ValueError("worker_log_budget_exhausted")
                        if (
                            sum(p.stat().st_size for p in folder.iterdir() if p.is_file())
                            > 2 * self.request.max_unit_bytes + 2 * self.request.max_metadata_bytes
                        ):
                            raise ValueError("worker_disk_budget_exhausted")
                        try:
                            process.wait(timeout=min(0.1, timeout))
                        except subprocess.TimeoutExpired:
                            pass
                    if not output.is_file():
                        raise ValueError(f"worker_exited_without_result:{process.returncode}")
                    result = read_json(output, self.request.max_metadata_bytes)[0]
                    if process.returncode or "error" in result:
                        raise ValueError(result.get("error", f"worker_exit:{process.returncode}"))
                    if result.get("engine") != "2.0" or not isinstance(result.get("payloads"), list):
                        raise ValueError("Unexpected PDF worker result contract")
                    yield result, folder
                finally:
                    # A reaped worker's process-group ID may already have been reused.
                    # Only signal a still-running child owned by this Popen instance.
                    if process.poll() is None:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    process.wait()

    def initialize(self):
        db, req = self.store.db, self.request
        db.executescript("""
          CREATE TABLE IF NOT EXISTS sources(id TEXT PRIMARY KEY,body TEXT NOT NULL,seal TEXT NOT NULL,
            state TEXT NOT NULL,inventory TEXT,inventory_hash TEXT,error TEXT);
          CREATE TABLE IF NOT EXISTS units(source TEXT NOT NULL REFERENCES sources(id),kind TEXT NOT NULL,
            number INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'pending',body TEXT,hash TEXT,
            bytes INTEGER NOT NULL DEFAULT 0,error TEXT,attempts INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(source,kind,number));
        """)
        contract = dict(req.identity(), source_dir=str(self.source.path))
        previous = self.store.get("identity")
        if previous and previous != contract:
            raise ValueError("PDF source or extraction contract changed; use a new directory")
        models = model_snapshot(
            req.docling_models_dir, self.tick, req.language if req.ocr != "never" else None
        )
        if self.store.get("models") and self.store.get("models") != models:
            raise ValueError("Document model weights/versions changed; use a new generation")
        self.source.open()
        self.source.prepare()
        count = selected = 0
        with db:
            for row in self.source.files():
                count += 1
                eligible, named = self.source.selection(row["id"], req.include, req.exclude, suffix=".pdf")
                row["selected"] = eligible and (named or row["magic"] == b"%PDF".hex())
                selected += row["selected"]
                row["file_mark"] = row.pop("mark")
                body, seal = bounded_json(row, req.max_metadata_bytes), source_identity(row)
                old = db.execute("SELECT body,seal FROM sources WHERE id=?", (row["id"],)).fetchone()
                if previous:
                    if old != (body, seal):
                        raise ValueError("PDF acquired source changed; use a new generation")
                else:
                    db.execute(
                        "INSERT INTO sources(id,body,seal,state) VALUES (?,?,?,?)",
                        (row["id"], body, seal, "pending" if row["selected"] else "not_selected"),
                    )
            if count != db.execute("SELECT count(*) FROM sources").fetchone()[0]:
                raise ValueError("PDF source inventory changed")
            if not selected:
                raise ValueError("No selected PDF files in the acquisition queue")
            associations = self.source.report["artifacts"]["associations"]
            old = self.store.get("associations")
            if old and old != associations:
                raise ValueError("PDF acquisition associations changed")
            self.store.set("identity", contract)
            self.store.set("associations", associations)
            self.store.set("models", models)
        self.archive = BinaryArchive(self.directory, db, req.max_blob_bytes, self.tick)
        self.validate()

    def validate(self):
        db = self.store.db
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("PDF checkpoint references corrupt")
        for key, body, seal, state, inventory, inventory_hash in db.execute(
            "SELECT id,body,seal,state,inventory,inventory_hash FROM sources ORDER BY id"
        ):
            self.tick()
            source = decode(body)
            if source_identity(source) != seal or key != source["id"]:
                raise ValueError("PDF source seal corrupt")
            if state not in ("pending", "ready", "failed", "not_selected") or source["selected"] != (
                state != "not_selected"
            ):
                raise ValueError("PDF source selection/state mismatch")
            expected = []
            if state == "ready":
                info = decode(inventory)
                if digest(inventory) != inventory_hash or info.get("state") != "ready":
                    raise ValueError("PDF inventory state mismatch")
                expected = [("embedded_file", i["index"]) for i in info["attachments"]] + [
                    ("page", n) for n in range(info["pages"])
                ]
            actual = [
                (k, n)
                for k, n in db.execute(
                    "SELECT kind,number FROM units WHERE source=? ORDER BY kind,number", (key,)
                )
            ]
            if expected != actual:
                raise ValueError("PDF unit inventory changed")
        for key, kind, number, status, body, hashed, size in db.execute(
            "SELECT source,kind,number,status,body,hash,bytes FROM units ORDER BY source,kind,number"
        ):
            self.tick()
            if body is not None:
                row = decode(body)
                if (
                    digest(body) != hashed
                    or len(body.encode()) + 1 != size
                    or size > self.request.max_record_bytes
                ):
                    raise ValueError("PDF record checkpoint corrupt")
                if row.get("_source") != {"file": key, "kind": kind, "number": number}:
                    raise ValueError("PDF record provenance corrupt")
                validate_references(row["record"], db)
                if status not in ("complete", "review") or bool(row["record"]["issues"]) != (
                    status == "review"
                ):
                    raise ValueError("PDF record status disagrees with extraction issues")
                self.record_bytes += size
            elif status not in ("pending", "failed") or size or hashed:
                raise ValueError("PDF unit has no matching record")
        if self.record_bytes + self.archive.size > self.request.max_output_bytes:
            raise ValueError("Existing PDF extraction exceeds output bound")

    def inventory(self):
        db, req = self.store.db, self.request
        for key, raw, state in db.execute("SELECT id,body,state FROM sources ORDER BY id"):
            if state != "pending" and not (state == "failed" and req.retry_failed):
                continue
            source = decode(raw)
            try:
                with self.worker(source, "inventory") as (result, _):
                    value = result["value"]
                    if value["state"] != "ready":
                        raise ValueError(value["state"])
                    total = value["pages"] + len(value["attachments"])
                    if db.execute("SELECT count(*) FROM units").fetchone()[0] + total > req.max_units:
                        raise ValueError("max_units_exceeded")
                    body = bounded_json(value, req.max_metadata_bytes)
                    with db:
                        db.execute(
                            "UPDATE sources SET state='ready',inventory=?,inventory_hash=?,error=NULL WHERE id=?",
                            (body, digest(body), key),
                        )
                        db.executemany(
                            "INSERT INTO units(source,kind,number) VALUES (?,?,?)",
                            [(key, "embedded_file", i["index"]) for i in value["attachments"]]
                            + [(key, "page", n) for n in range(value["pages"])],
                        )
                    self.inventoried += 1
            except ValueError as exc:
                with db:
                    db.execute("UPDATE sources SET state='failed',error=? WHERE id=?", (str(exc)[:1500], key))

    def acquire_unit(self, source, kind, number):
        db, req = self.store.db, self.request
        start_size = self.archive.size
        with self.worker(source, "page" if kind == "page" else "embedded_file", number) as (result, folder):
            refs = []
            try:
                with db:
                    for item in result["payloads"]:
                        if not re.fullmatch(r"payload-\d{6}\.bin", item["file"]):
                            raise ValueError("Invalid worker payload path")
                        refs.append(
                            self.archive.append(
                                folder / item["file"],
                                item,
                                req.max_output_bytes - self.record_bytes - self.archive.size,
                            )
                        )

                    used = set()

                    def replace(value):
                        if isinstance(value, list):
                            return [replace(v) for v in value]
                        if isinstance(value, dict):
                            if set(value) == {"$payload"}:
                                index = value["$payload"]
                                if type(index) is not int or not 0 <= index < len(refs):
                                    raise ValueError("Invalid worker binary reference")
                                used.add(index)
                                return refs[index]
                            return {k: replace(v) for k, v in value.items()}
                        return value

                    value = replace(result["value"])
                    if used != set(range(len(refs))):
                        raise ValueError("Unreferenced worker binary payload")
                    envelope = {
                        "_source": {"file": source["id"], "kind": kind, "number": number},
                        "record": value,
                    }
                    raw = bounded_json(envelope, req.max_record_bytes - 1)
                    size = len(raw.encode()) + 1
                    if self.record_bytes + self.archive.size + size > req.max_output_bytes:
                        raise ValueError("output_byte_budget_exhausted")
                    status = "review" if value["issues"] else "complete"
                    self.archive.flush()
                    db.execute(
                        "UPDATE units SET status=?,body=?,hash=?,bytes=?,error=NULL,attempts=attempts+1 WHERE source=? AND kind=? AND number=?",
                        (status, raw, digest(raw), size, source["id"], kind, number),
                    )
                self.record_bytes += size
                self.added += 1
            except BaseException:
                self.archive.rollback(start_size)
                raise

    def collect(self):
        self.started = time.monotonic()
        try:
            self.inventory()
            for key, kind, number, status, source, old_bytes in self.store.db.execute(
                "SELECT u.source,u.kind,u.number,u.status,s.body,u.bytes FROM units u JOIN sources s ON s.id=u.source ORDER BY u.source,u.kind,u.number"
            ):
                if status != "pending" and not (self.request.retry_failed and status in ("failed", "review")):
                    continue
                if self.attempted >= self.request.max_units_per_run:
                    raise PDFStop("unit_budget_exhausted")
                if status == "review":
                    # Retrying an incomplete extraction replaces its record; previously committed binaries stay.
                    self.record_bytes -= old_bytes
                self.attempted += 1
                try:
                    self.acquire_unit(decode(source), kind, number)
                except ValueError as exc:
                    if status == "review":
                        self.record_bytes += old_bytes
                        with self.store.db:
                            self.store.db.execute(
                                "UPDATE units SET error=?,attempts=attempts+1 WHERE source=? AND kind=? AND number=?",
                                (str(exc)[:1500], key, kind, number),
                            )
                    else:
                        with self.store.db:
                            self.store.db.execute(
                                "UPDATE units SET status='failed',error=?,attempts=attempts+1 WHERE source=? AND kind=? AND number=?",
                                (str(exc)[:1500], key, kind, number),
                            )
                except PDFStop:
                    if status == "review":
                        self.record_bytes += old_bytes
                    raise
        except PDFStop as exc:
            self.reason = str(exc)

    def report(self):
        db = self.store.db
        self.validating = time.monotonic()
        if model_snapshot(
            self.request.docling_models_dir,
            self.tick,
            self.request.language if self.request.ocr != "never" else None,
        ) != self.store.get("models"):
            raise ValueError("Document model weights/versions changed during extraction")
        for (body,) in db.execute("SELECT body FROM sources"):
            row = decode(body)
            if list(file_mark(Path(row["file"]))) != row["file_mark"]:
                raise ValueError("PDF source changed during extraction")
        states = dict(db.execute("SELECT status,count(*) FROM units GROUP BY status"))
        source_states = dict(db.execute("SELECT state,count(*) FROM sources GROUP BY state"))
        accepted = (
            not self.reason
            and all(k in ("ready", "not_selected") for k in source_states)
            and all(k == "complete" for k in states)
        )
        records = export_jsonl(
            self.directory / "records.jsonl",
            (
                decode(body)
                for (body,) in db.execute(
                    "SELECT body FROM units WHERE body IS NOT NULL ORDER BY source,kind,number"
                )
            ),
        )
        sources = export_jsonl(
            self.directory / "sources.jsonl",
            (
                {
                    "source": decode(body),
                    "state": state,
                    "inventory": decode(inv) if inv else None,
                    "error": error,
                }
                for body, state, inv, error in db.execute(
                    "SELECT body,state,inventory,error FROM sources ORDER BY id"
                )
            ),
        )
        units = export_jsonl(
            self.directory / "units.jsonl",
            (
                {
                    "file": key,
                    "kind": kind,
                    "number": number,
                    "status": status,
                    "error": error,
                    "attempts": attempts,
                }
                for key, kind, number, status, error, attempts in db.execute(
                    "SELECT source,kind,number,status,error,attempts FROM units ORDER BY source,kind,number"
                )
            ),
        )
        binaries = export_jsonl(
            self.directory / "blobs.jsonl",
            (
                {"sha256": h, "offset": o, "bytes": n}
                for h, o, n in db.execute("SELECT hash,offset,bytes FROM blobs ORDER BY offset,bytes,hash")
            ),
        )
        associations = export_jsonl(self.directory / "associations.jsonl", self.source.associations())

        def links():
            for key, number, body in db.execute(
                "SELECT source,number,body FROM units WHERE kind='page' AND body IS NOT NULL ORDER BY source,number"
            ):
                for index, link in enumerate(decode(body)["record"]["links"]):
                    yield {
                        "file": key,
                        "page": number + 1,
                        "index": index,
                        "link": link,
                        "state": "declared_not_followed",
                    }

        hyperlinks = export_jsonl(self.directory / "links.jsonl", links())
        report = {
            "schema_version": 1,
            "status": "complete" if accepted else "partial",
            "accepted": accepted,
            "reason": self.reason,
            "source_states": source_states,
            "unit_states": states,
            "records": records["rows"],
            "units_attempted_this_run": self.attempted,
            "units_added_this_run": self.added,
            "inventories_this_run": self.inventoried,
            "binary_bytes": self.archive.size,
            "record_bytes": self.record_bytes,
            "coverage": "selected_acquired_pdf_pages_and_embedded_files",
            "quality_scope": "page processing and retained evidence; OCR/table/reading-order accuracy is not independently guaranteed",
            "engines_and_models": self.store.get("models"),
            "artifacts": {
                "dataset": records,
                "sources": sources,
                "units": units,
                "blobs": binaries,
                "associations": associations,
                "links": hyperlinks,
                "binary_pack": str(self.directory / "blobs.bin"),
                "checkpoint": str(self.directory / "documents.sqlite3"),
            },
            "updated_at": utcnow(),
        }
        no_symlink(self.directory / "report.json")
        atomic_write(self.directory / "report.json", json.dumps(report, indent=2))
        with db:
            self.store.set("report", report)
        return report

    def run(self):
        no_symlink(self.directory)
        if self.directory == self.source.path or self.directory in self.source.path.parents:
            raise ValueError("PDF output must not replace its source directory")
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        no_symlink(self.directory / "documents.lock")
        try:
            with ExitStack() as stack:
                for path in sorted((self.directory / "documents.lock", self.source.path / "files.lock")):
                    stack.enter_context(FileLock(path, timeout=0))
                if not (self.directory / "documents.sqlite3").exists() and any(
                    p.name != "documents.lock" for p in self.directory.iterdir()
                ):
                    raise ValueError("Choose an empty PDF output directory")
                self.store = FileStore(self.directory, "documents")
                self.initialize()
                self.collect()
                return self.report()
        except LockTimeout:
            return {"status": "busy", "accepted": False, "reason": "Source or PDF extraction is in use"}
        finally:
            if self.archive:
                self.archive.close()
            if self.store:
                self.store.close()
            self.source.close()


def extract_documents(request: PDFRequest, output):
    return PDFJob(request, output).run()
