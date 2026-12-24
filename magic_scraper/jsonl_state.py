"""Check original-line transformations, indexed references and committed hash chains."""

import hashlib
from .batch_spec import digest
from .dataset_source import bounded_json, decode
from .jsonl_reader import line_value
from .jsonl_spec import JSONLinesProblem
from .manifest_links import ManifestResolver, index_receipt

EMPTY = hashlib.sha256(b"").hexdigest()


def checkpoint_lines(db, req, tick=lambda: None):
    resolver = ManifestResolver(db, req, tick)
    for key, saved, expected_chain, complete in db.execute(
        "SELECT source,next_line,chain,complete FROM streams ORDER BY source"
    ):
        if type(saved) is not int or saved < 0 or complete not in (0, 1):
            raise ValueError("JSONL stream cursor corrupt")
        aliases = resolver.aliases(key)
        cursor = db.execute(
            "SELECT ordinal,kind,substr(CAST(body AS BLOB),1,?),hash,bytes,length(CAST(body AS BLOB)) FROM lines WHERE source=? ORDER BY ordinal",
            (req.max_record_bytes + 1, key),
        )
        seen, position, chain = 0, 0, EMPTY
        pending_row = None
        while True:
            # Row count and aggregate body bytes are both bounded, including read-side verification.
            batch, wanted, total = [], [], 0
            for _ in range(req.batch_lines):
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
                    or size != actual + 1
                    or size > req.max_record_bytes
                    or len(raw) != actual
                    or digest(raw.decode()) != hashed
                ):
                    raise ValueError("JSONL checkpoint record hash or position corrupt")
                total += size
                if total > req.max_batch_bytes:
                    raise ValueError("JSONL validation batch exceeds byte bound; lower batch_lines")
                value = decode(raw)
                try:
                    original = value["raw_line"].encode("utf-8")
                    expected = line_value(original, key, number, position, req, tick)
                except (KeyError, AttributeError, UnicodeError, JSONLinesProblem) as exc:
                    raise ValueError("JSONL original-line evidence corrupt or exceeds limits") from exc
                if kind != expected["_source"]["kind"]:
                    raise ValueError("JSONL line kind corrupt")
                wanted.append(expected)
                batch.append((value, raw.decode(), kind, hashed))
                seen += 1
                position += len(original)
                chain = digest(chain + hashed)
            if not batch:
                break
            try:
                resolver.resolve(wanted, aliases)
            except JSONLinesProblem as exc:
                raise ValueError("JSONL reference validation exceeds limits") from exc
            for (value, raw, kind, hashed), expected in zip(batch, wanted):
                if value != expected or bounded_json(expected, req.max_record_bytes - 1) != raw:
                    raise ValueError(
                        "JSONL decoded values or member references differ from original-line evidence"
                    )
                yield kind, hashed
        if seen != saved or chain != expected_chain:
            raise ValueError("JSONL committed line count or chain corrupt")
        declared = db.execute(
            "SELECT json_extract(body,'$.bytes') FROM sources WHERE id=?", (key,)
        ).fetchone()
        if (
            not declared
            or type(declared[0]) is not int
            or position > declared[0]
            or complete
            and position != declared[0]
        ):
            raise ValueError("JSONL consumed byte count disagrees with source")


def check_index(db, req, expected, tick=lambda: None):
    if index_receipt(db, req, tick) != expected:
        raise ValueError("JSONL observed-member index seal changed")
