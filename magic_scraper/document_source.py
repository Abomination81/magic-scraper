"""Read-only document extraction validation; does not load PDF/OCR engines."""

import hashlib
import time

from .batch import no_symlink
from .batch_spec import digest
from .binary_archive import validate_references
from .dataset_source import decode, file_mark
from .downloads import CHUNK
from .file_source import source_identity
from .recipes import canonical


def prepare_documents(source):
    db, report, started = source.db, source.report, time.monotonic()

    def tick():
        if time.monotonic() - started > source.limits.max_validation_seconds:
            raise ValueError("Document validation time bound exceeded")

    if source.meta("report") != report:
        raise ValueError("Document report disagrees with checkpoint")
    states = dict(db.execute("SELECT status,count(*) FROM units GROUP BY status"))
    sources = dict(db.execute("SELECT state,count(*) FROM sources GROUP BY state"))
    if states != report["unit_states"] or sources != report["source_states"]:
        raise ValueError("Document completion counts disagree with checkpoint")
    complete = (
        bool(sources.get("ready"))
        and all(k in ("ready", "not_selected") for k in sources)
        and all(k == "complete" for k in states)
        and not report["reason"]
    )
    if complete != report["accepted"] or complete != (report["status"] == "complete"):
        raise ValueError("Document completion disagrees with checkpoint")
    for key, raw, seal, state, inventory, sealed in db.execute(
        "SELECT id,body,seal,state,inventory,inventory_hash FROM sources ORDER BY id"
    ):
        tick()
        data = decode(raw)
        if (
            source_identity(data) != seal
            or key != data["id"]
            or data["selected"] != (state != "not_selected")
        ):
            raise ValueError("Document source inventory corrupt")
        expected = []
        if state == "ready":
            if digest(inventory) != sealed:
                raise ValueError("Document PDF inventory corrupt")
            info = decode(inventory)
            expected = [("embedded_file", i["index"]) for i in info["attachments"]] + [
                ("page", n) for n in range(info["pages"])
            ]
        actual = list(db.execute("SELECT kind,number FROM units WHERE source=? ORDER BY kind,number", (key,)))
        if actual != expected:
            raise ValueError("Document unit roster corrupt")
    count, size = db.execute(
        "SELECT count(*),coalesce(sum(bytes),0) FROM units WHERE body IS NOT NULL"
    ).fetchone()
    if count != report["records"] or size != report["record_bytes"]:
        raise ValueError("Document record counts disagree with checkpoint")
    source.expected_rows = count
    source.adapter = "pdf"
    source.checkpoint = digest(
        canonical([source.meta("identity"), source.meta("models"), report["artifacts"]["dataset"]["sha256"]])
    )
    source.evidence.update(
        completion=report["status"],
        coverage=report["coverage"],
        adapter="pdf",
        snapshot_consistency="verified_local_artifacts",
        quality_scope=report["quality_scope"],
    )
    path = source.path / "blobs.bin"
    no_symlink(path)
    mark, end = file_mark(path), 0
    if mark[2] > source.limits.max_input_bytes:
        raise ValueError("Document binary archive exceeds max_input_bytes")
    with path.open("rb") as stream:
        for hashed, offset, length in db.execute(
            "SELECT hash,offset,bytes FROM blobs ORDER BY offset,bytes,hash"
        ):
            tick()
            if offset != end or length < 0:
                raise ValueError("Document binary archive index corrupt")
            check, left = hashlib.sha256(), length
            while left:
                tick()
                chunk = stream.read(min(CHUNK, left))
                if not chunk:
                    raise ValueError("Document binary archive truncated")
                check.update(chunk)
                left -= len(chunk)
            if check.hexdigest() != hashed:
                raise ValueError("Document binary content corrupt")
            end += length
        if stream.read(1) or end != report["binary_bytes"] or file_mark(path) != mark:
            raise ValueError("Document binary archive changed")
    source.additional_marks = [(path, mark)]


def document_rows(source):
    ordinal = 0
    for key, kind, number, status, raw, hashed, size in source.db.execute(
        "SELECT source,kind,number,status,body,hash,bytes FROM units ORDER BY source,kind,number"
    ):
        if raw is None:
            if status not in ("pending", "failed") or hashed or size:
                raise ValueError("Document unit has no record")
            continue
        row = decode(raw)
        if digest(raw) != hashed or len(raw.encode()) + 1 != size or size > source.limits.max_record_bytes:
            raise ValueError("Document record checkpoint corrupt")
        if row.get("_source") != {"file": key, "kind": kind, "number": number}:
            raise ValueError("Document record provenance corrupt")
        if status not in ("complete", "review") or bool(row["record"]["issues"]) != (status == "review"):
            raise ValueError("Document record status corrupt")
        validate_references(row["record"], source.db)
        ordinal += 1
        yield None, ordinal, hashed
