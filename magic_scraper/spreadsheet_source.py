"""Read-only spreadsheet checkpoint and catalog verification for reconciliation."""

import hashlib
import time
from pathlib import Path
from .batch import no_symlink
from .batch_spec import digest
from .dataset_source import decode, file_mark
from .file_source import source_identity
from .recipes import canonical
from .spreadsheet_state import checkpoint_rows


def prepare_spreadsheet(source):
    report, db = source.report, source.db
    started = time.monotonic()
    if source.meta("report") != report:
        raise ValueError("Spreadsheet report disagrees with checkpoint")
    files, done, count, issues = db.execute(
        "SELECT count(*),sum(complete),sum(next_item),sum(issue!='') FROM streams"
    ).fetchone()
    cells = db.execute("SELECT count(*) FROM items WHERE kind='cell'").fetchone()[0]
    if (files, done, count, issues, cells, cells) != (
        report["files"],
        report["completed_files"],
        report["items"],
        report["unresolved_files"],
        report["cells"],
        report["rows"],
    ):
        raise ValueError("Spreadsheet report counts disagree with checkpoint")
    if bool(report["accepted"]) != (files == done and not issues and not report["reason"]):
        raise ValueError("Spreadsheet completion disagrees with checkpoint")
    for key, body, seal in db.execute("SELECT id,body,seal FROM sources ORDER BY id"):
        row = decode(body)
        if row["id"] != key or source_identity(row) != seal:
            raise ValueError("Spreadsheet source seal corrupt")
        if bool(db.execute("SELECT 1 FROM streams WHERE source=?", (key,)).fetchone()) != row["selected"]:
            raise ValueError("Spreadsheet selected-source inventory corrupt")
    # Metadata is a public companion to cell values, so validate its exported bytes too.
    source.additional_marks = []
    for name in ("metadata", "items", "sources", "associations"):
        receipt = report["artifacts"][name]
        path = source.path / (name + ".jsonl")
        if Path(receipt["path"]).name != path.name:
            raise ValueError("Spreadsheet artifact location corrupt")
        no_symlink(path)
        mark = file_mark(path)
        hashed, size, rows = hashlib.sha256(), 0, 0
        with path.open("rb") as stream:
            while raw := stream.readline(source.limits.max_record_bytes + 1):
                if time.monotonic() - started > source.limits.max_validation_seconds:
                    raise ValueError("Spreadsheet catalog validation time bound exceeded")
                if len(raw) > source.limits.max_record_bytes:
                    raise ValueError("Spreadsheet catalog record exceeds bound")
                hashed.update(raw)
                size += len(raw)
                rows += 1
        if (size, rows, hashed.hexdigest()) != (
            receipt["bytes"],
            receipt["rows"],
            receipt["sha256"],
        ) or file_mark(path) != mark:
            raise ValueError("Spreadsheet catalog hash/size/count mismatch")
        source.additional_marks.append((path, mark))
    source.expected_rows = cells
    source.checkpoint = digest(canonical(source.meta("identity")) + report["artifacts"]["dataset"]["sha256"])
    source.adapter = "spreadsheet"
    source.evidence.update(
        completion=report["status"],
        coverage=report["coverage"],
        adapter="spreadsheet",
        source_scope=report["source_scope"],
        snapshot_consistency="verified_local_spreadsheet_extraction",
    )


def spreadsheet_rows(source):
    started = time.monotonic()

    def tick():
        if time.monotonic() - started > source.limits.max_validation_seconds:
            raise ValueError("Spreadsheet dataset validation time bound exceeded")

    for ordinal, hashed in checkpoint_rows(source.db, source.limits.max_record_bytes, tick):
        yield None, ordinal, hashed
