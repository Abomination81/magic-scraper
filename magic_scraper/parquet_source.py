"""Validate extracted dataset checkpoints without requiring the optional Arrow reader."""

import hashlib
import time

from .batch import no_symlink
from .batch_spec import digest
from .dataset_source import decode, file_mark
from .downloads import CHUNK


def prepare_extraction(source):
    started = time.monotonic()
    report, db = source.report, source.db
    if source.meta("report") != report:
        raise ValueError("Extraction report disagrees with checkpoint")
    groups, done, expected, rows = db.execute(
        "SELECT count(*),coalesce(sum(complete),0),coalesce(sum(expected),0),coalesce(sum(next_row),0) FROM groups"
    ).fetchone()
    if (
        rows != report["rows"]
        or expected != report["expected_rows"]
        or (groups, done) != (report["row_groups"], report["completed_row_groups"])
    ):
        raise ValueError("Extraction report counts disagree with checkpoint")
    complete = groups == done and expected == rows
    if bool(report["accepted"]) != (complete and not report["reason"]):
        raise ValueError("Extraction completion disagrees with checkpoint")
    source.expected_rows = rows
    source.checkpoint = digest(str(source.meta("identity")) + report["artifacts"]["dataset"]["sha256"])
    source.evidence.update(
        completion=report["status"],
        coverage=report["coverage"],
        adapter="parquet",
        source_scope=report["source_scope"],
        snapshot_consistency="verified_local_files",
    )
    source.adapter = "parquet"
    path = source.path / "blobs.bin"
    no_symlink(path)
    mark, end = file_mark(path), 0
    if mark[2] > source.limits.max_input_bytes:
        raise ValueError("Extraction binary pack exceeds max_input_bytes")
    with path.open("rb") as stream:
        for hashed, offset, size in db.execute(
            "SELECT hash,offset,bytes FROM blobs ORDER BY offset,bytes,hash"
        ):
            if time.monotonic() - started > source.limits.max_validation_seconds:
                raise ValueError("Extraction binary validation time bound exceeded")
            if offset != end or size < 0:
                raise ValueError("Extraction binary index corrupt")
            check, left = hashlib.sha256(), size
            while left:
                if time.monotonic() - started > source.limits.max_validation_seconds:
                    raise ValueError("Extraction binary validation time bound exceeded")
                chunk = stream.read(min(CHUNK, left))
                if not chunk:
                    raise ValueError("Extraction binary pack truncated")
                check.update(chunk)
                left -= len(chunk)
            if check.hexdigest() != hashed:
                raise ValueError("Extraction binary content corrupt")
            end += size
        if stream.read(1) or end != report["binary_bytes"] or file_mark(path) != mark:
            raise ValueError("Extraction binary pack changed")
    source.additional_marks = [(path, mark)]


def extraction_rows(source):
    ordinal = 0
    for key, number, expected, saved, chain, complete in source.db.execute(
        "SELECT source,number,expected,next_row,chain,complete FROM groups ORDER BY source,number"
    ):
        seen, check = 0, hashlib.sha256(b"").hexdigest()
        for group_row, raw, hashed, size in source.db.execute(
            "SELECT group_row,body,hash,bytes FROM records WHERE source=? AND group_no=? ORDER BY group_row",
            (key, number),
        ):
            seen += 1
            ordinal += 1
            row = decode(raw)
            if (
                group_row != seen
                or digest(raw) != hashed
                or size != len(raw.encode()) + 1
                or size > source.limits.max_record_bytes
            ):
                raise ValueError("Extraction record checkpoint corrupt")
            if (
                row.get("_source", {}).get("file") != key
                or row["_source"]["row_group"] != number
                or row["_source"]["row_in_group"] != group_row
            ):
                raise ValueError("Extraction provenance corrupt")
            check = digest(check + hashed)
            yield None, ordinal, hashed
        if seen != saved or seen > expected or chain != check or complete and seen != expected:
            raise ValueError("Extraction record chain/count mismatch")
