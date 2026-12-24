"""Streaming verification of local collection records and page accounting."""

import hashlib
import json
import re


def validate_local(store, *, verify_export=True, key_paths=()):
    state = store.state
    for field in ("row_count", "page_count", "records_bytes", "duplicates"):
        if type(state.get(field)) is not int or state[field] < 0:
            raise ValueError("Collection checkpoint totals corrupt")
    seen = size = duplicates = pages = 0
    dataset = hashlib.sha256() if verify_export else None
    for number, url_hash, body_hash, rows_hash, count, added in store.db.execute(
        "SELECT number,url_hash,body_hash,rows_hash,row_count,added FROM pages ORDER BY number"
    ):
        store.tick()
        pages += 1
        if (
            number != pages
            or type(count) is not int
            or type(added) is not int
            or not 0 <= added <= count
            or any(
                not isinstance(h, str) or not re.fullmatch(r"[a-f0-9]{64}", h)
                for h in (url_hash, body_hash, rows_hash)
            )
        ):
            raise ValueError("Collection page receipt corrupt")
        page_hash, page_rows = hashlib.sha256(b"["), 0
        for ordinal, body, record_hash, key in store.db.execute(
            "SELECT ordinal,body,body_hash,key FROM records WHERE page=? ORDER BY ordinal", (number,)
        ):
            store.tick()
            seen += 1
            if not isinstance(body, str):
                raise ValueError("Stored record failed integrity verification")
            raw = body.encode()
            if ordinal != seen or hashlib.sha256(raw).hexdigest() != record_hash:
                raise ValueError("Stored record failed integrity verification")
            # Original writes are strict JSON. Reject rehashed invalid JSON too.
            row = json.loads(body, parse_constant=invalid_constant)
            if key_paths and store.stable_key(row, key_paths) != key:
                raise ValueError("Stored record key failed integrity verification")
            if page_rows:
                page_hash.update(b",")
            page_hash.update(raw)
            page_rows += 1
            if dataset is not None:
                dataset.update(raw + b"\n")
            size += len(raw) + 1
        page_hash.update(b"]")
        if page_rows != added or (count == added and page_hash.hexdigest() != rows_hash):
            raise ValueError("Collection page records disagree with receipt")
        duplicates += count - added
    # Detect orphan records as well as missing or noncontiguous pages.
    if (
        seen != state["row_count"]
        or size != state["records_bytes"]
        or pages != state["page_count"]
        or duplicates != state["duplicates"]
        or store.db.execute("SELECT COUNT(*) FROM records").fetchone()[0] != seen
    ):
        raise ValueError("Collection records disagree with committed checkpoint totals")
    path = store.directory / "records.jsonl"
    if dataset is not None and path.exists():
        actual = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                store.tick()
                actual.update(chunk)
        if actual.hexdigest() != dataset.hexdigest():
            raise ValueError("Saved collection dataset differs from verified records")
    store.tick()


def invalid_constant(_):
    raise ValueError("Stored collection record contains a nonfinite JSON number")
