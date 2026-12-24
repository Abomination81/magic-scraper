"""Verify JSON extraction catalogs against the checkpoint and original receipts."""

import hashlib
from pathlib import Path

from .batch import no_symlink
from .dataset_source import DatasetSource, decode, file_mark


def verify_catalogs(
    source: DatasetSource, report: dict, catalogs: dict, tick, *, label: str, records: str
) -> None:
    for name, filename in [
        (records, f"{records}.jsonl"),
        ("member_links", "member-links.jsonl"),
        ("sources", "sources.jsonl"),
        ("associations", "associations.jsonl"),
        ("streams", "streams.jsonl"),
    ]:
        path, receipt = source.path / filename, report["artifacts"][name]
        no_symlink(path)
        if Path(receipt["path"]).name != filename:
            raise ValueError(f"{label} artifact location corrupt")
        mark, hashed, size, count = file_mark(path), hashlib.sha256(), 0, 0
        if mark[2] > source.limits.max_input_bytes:
            raise ValueError(f"{label} companion catalog exceeds input bound")
        expected = catalogs.get(name)
        end = object()
        with path.open("rb") as stream:
            while raw := stream.readline(source.limits.max_record_bytes + 1):
                tick()
                if len(raw) > source.limits.max_record_bytes:
                    raise ValueError(f"{label} companion catalog record exceeds bound")
                if expected is not None and decode(raw) != next(expected, end):
                    raise ValueError(f"{label} companion catalog disagrees with checkpoint: " + name)
                hashed.update(raw)
                size += len(raw)
                count += 1
        if expected is not None and next(expected, end) is not end:
            raise ValueError(f"{label} companion catalog is incomplete: " + name)
        if (size, count, hashed.hexdigest()) != (
            receipt["bytes"],
            receipt["rows"],
            receipt["sha256"],
        ) or file_mark(path) != mark:
            raise ValueError(f"{label} companion catalog hash/count mismatch")
        if name == "associations" and any(
            receipt[k] != source.meta("associations")[k] for k in ("bytes", "rows", "sha256")
        ):
            raise ValueError(f"{label} parent association receipt changed")
        source.additional_marks.append((path, mark))
