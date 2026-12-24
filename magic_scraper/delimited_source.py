"""Read-only delimited dataset verification for reconciliation and projection."""

import time
from .batch_spec import digest
from .dataset_source import decode
from .delimited import checkpoint_rows
from .file_source import source_identity
from .recipes import canonical


def prepare_delimited(source):
    report, db = source.report, source.db
    if source.meta("report") != report:
        raise ValueError("Delimited report disagrees with checkpoint")
    files, done, rows, issues = db.execute(
        "SELECT count(*),sum(complete),sum(next_row),sum(issue!='') FROM streams"
    ).fetchone()
    if (files, done, rows, issues) != (
        report["files"],
        report["completed_files"],
        report["rows"],
        report["unresolved_files"],
    ):
        raise ValueError("Delimited report counts disagree with checkpoint")
    if bool(report["accepted"]) != (files == done and not issues and not report["reason"]):
        raise ValueError("Delimited completion disagrees with checkpoint")
    for key, raw, seal in db.execute("SELECT id,body,seal FROM sources ORDER BY id"):
        value = decode(raw)
        if value["id"] != key or source_identity(value) != seal:
            raise ValueError("Delimited source seal corrupt")
        if bool(db.execute("SELECT 1 FROM streams WHERE source=?", (key,)).fetchone()) != value["selected"]:
            raise ValueError("Delimited selected-source inventory corrupt")
    source.expected_rows = rows
    source.checkpoint = digest(canonical(source.meta("identity")) + report["artifacts"]["dataset"]["sha256"])
    source.adapter = "delimited"
    source.evidence.update(
        completion=report["status"],
        coverage=report["coverage"],
        adapter="delimited",
        source_scope=report["source_scope"],
        snapshot_consistency="verified_local_extraction",
    )


def delimited_rows(source):
    started = time.monotonic()

    def tick():
        if time.monotonic() - started > source.limits.max_validation_seconds:
            raise ValueError("Delimited dataset validation time bound exceeded")

    for number, hashed in checkpoint_rows(source.db, source.limits.max_record_bytes, tick):
        yield None, number, hashed
