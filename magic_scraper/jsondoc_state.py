"""Replay bounded JSON records and complete framing against acquired originals."""

import hashlib
from pathlib import Path
from .batch import no_symlink
from .batch_spec import digest
from .dataset_source import bounded_json, decode, file_mark
from .file_source import source_identity
from .jsondoc_reader import Reader
from .jsondoc_spec import JSONDocumentProblem
from .manifest_links import ManifestResolver, index_receipt

EMPTY = hashlib.sha256(b"").hexdigest()


def checkpoint_items(db, req, tick=lambda: None):
    resolver = ManifestResolver(db, req, tick)
    input_bytes = 0
    for key, saved, expected_chain, complete, framing_raw, framing_hash, framing_size in db.execute(
        "SELECT source,next_item,chain,complete,coalesce(substr(CAST(framing AS BLOB),1,?),x''),framing_hash,length(CAST(framing AS BLOB)) FROM streams ORDER BY source",
        (req.max_metadata_bytes + 1,),
    ):
        if framing_size > req.max_metadata_bytes or len(framing_raw) != framing_size:
            raise ValueError("JSON document framing metadata exceeds bound")
        framing = framing_raw.decode("utf-8")
        if type(saved) is not int or saved < 0 or complete not in (0, 1):
            raise ValueError("JSON document cursor corrupt")
        row = db.execute(
            "SELECT substr(CAST(body AS BLOB),1,?),seal FROM sources WHERE id=?",
            (req.max_metadata_bytes + 1, key),
        ).fetchone()
        if row is None or len(row[0]) > req.max_metadata_bytes:
            raise ValueError("JSON document source metadata missing or oversized")
        source = decode(row[0])
        if source["id"] != key or source_identity(source) != row[1] or not source["selected"]:
            raise ValueError("JSON document source seal corrupt")
        if type(source["bytes"]) is not int or source["bytes"] < 0:
            raise ValueError("JSON document source byte count corrupt")
        input_bytes += source["bytes"]
        if input_bytes > req.max_input_bytes:
            raise ValueError("JSON document originals exceed input bound")
        if bool(framing) != bool(complete) or bool(framing_hash) != bool(complete):
            raise ValueError("JSON document completion framing corrupt")
        if framing and (len(framing.encode()) > req.max_metadata_bytes or digest(framing) != framing_hash):
            raise ValueError("JSON document framing hash corrupt")
        path = Path(source["file"])
        no_symlink(path)
        if list(file_mark(path)) != source["file_mark"]:
            raise ValueError("JSON document original source changed")
        aliases = resolver.aliases(key)
        cursor = db.execute(
            "SELECT ordinal,kind,substr(CAST(body AS BLOB),1,?),hash,bytes,length(CAST(body AS BLOB)) FROM items WHERE source=? ORDER BY ordinal",
            (req.max_record_bytes + 1, key),
        )
        seen, chain = 0, EMPTY
        pending_row = None
        with path.open("rb") as stream:
            reader = Reader(stream, key, req, tick)
            actual_items = iter(reader)
            while True:
                batch, wanted, total = [], [], 0
                for _ in range(req.batch_items):
                    row = pending_row if pending_row is not None else cursor.fetchone()
                    pending_row = None
                    if row is None:
                        break
                    tick()
                    number, kind, raw, hashed, size, actual = row
                    if batch and total + size > req.max_batch_bytes:
                        pending_row = row
                        break
                    if (
                        number != seen + 1
                        or kind != "json"
                        or size != actual + 1
                        or size > req.max_record_bytes
                        or len(raw) != actual
                        or digest(raw.decode()) != hashed
                    ):
                        raise ValueError("JSON document checkpoint record hash or position corrupt")
                    total += size
                    if total > req.max_batch_bytes:
                        raise ValueError("JSON document validation batch exceeds byte bound")
                    try:
                        expected = next(actual_items)
                    except (StopIteration, JSONDocumentProblem) as exc:
                        raise ValueError("JSON document source differs from its committed prefix") from exc
                    batch.append((raw.decode(), hashed))
                    wanted.append(expected)
                    seen += 1
                    chain = digest(chain + hashed)
                if not batch:
                    break
                try:
                    resolver.resolve(wanted, aliases)
                except JSONDocumentProblem as exc:
                    raise ValueError("JSON document reference validation exceeds limits") from exc
                for (raw, hashed), expected in zip(batch, wanted):
                    if bounded_json(expected, req.max_record_bytes - 1) != raw:
                        raise ValueError("JSON document record differs from original bytes or references")
                    yield "json", hashed
            if seen != saved or chain != expected_chain:
                raise ValueError("JSON document item count or chain corrupt")
            if complete:
                try:
                    if next(actual_items, None) is not None:
                        raise ValueError("Completed JSON document has additional records")
                except JSONDocumentProblem as exc:
                    raise ValueError("Completed JSON document framing changed") from exc
                if (
                    reader.receipt is None
                    or reader.receipt["bytes"] != source["bytes"]
                    or reader.receipt["sha256"] != source["sha256"]
                    or bounded_json(reader.receipt, req.max_metadata_bytes) != framing
                ):
                    raise ValueError("JSON document completion differs from original source")
        if list(file_mark(path)) != source["file_mark"]:
            raise ValueError("JSON document source changed during replay")


def check_index(db, req, expected, tick=lambda: None):
    if index_receipt(db, req, tick) != expected:
        raise ValueError("JSON document observed-member index seal changed")
