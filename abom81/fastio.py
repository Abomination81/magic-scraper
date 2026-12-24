"""
Bulk ingest — many small datasets, decoded + written as fast as possible.
===================================================================================
The bottleneck for "1-2 pages × 50k datasets" isn't one big file — it's the
per-item overhead of ingest → decode → write, 50k times. This drives it to the
edge of what the hardware allows:

  • DECODE with the fastest parser available (pysimdjson lazy → orjson → json),
    parallelized across cores for CPU-bound decode.
  • WRITE columnar in ONE streaming pass: append RecordBatches to a single Parquet
    file via pyarrow ParquetWriter — never 50k small files, never per-record I/O.
  • Stream, don't buffer: process in chunks so memory stays flat regardless of N.

Parquet out is ~10x smaller than JSON/CSV and column-pushdown makes downstream
analytics order-of-magnitude faster. Deterministic. No LLM.
"""

from __future__ import annotations

import glob
import os
from concurrent.futures import ProcessPoolExecutor

from abom81.util import extract_records


# ---------------------------------------------------------------------------
# Fastest JSON decode available (simdjson is worth it in the bulk-decode path)
# ---------------------------------------------------------------------------
def _decode(raw):
    try:
        import simdjson
        return simdjson.loads(raw)
    except Exception:
        try:
            import orjson
            return orjson.loads(raw if isinstance(raw, (bytes, bytearray)) else raw.encode())
        except Exception:
            import json
            return json.loads(raw)


def _records_of(data):
    """Record dicts from any envelope; a lone dict counts as one record."""
    recs = extract_records(data, unwrap=True)
    if recs is not None:
        return [r for r in recs if isinstance(r, dict)]
    return [data] if isinstance(data, dict) else []


def _decode_file(path):
    try:
        with open(path, "rb") as f:
            return _records_of(_decode(f.read()))
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Streaming Parquet writer over parallel-decoded inputs
# ---------------------------------------------------------------------------
def bulk_ingest(inputs, out_path: str, workers: int = 0, batch_rows: int = 50000,
                is_paths: bool = True) -> dict:
    """
    Ingest many small datasets and stream them into ONE Parquet file at max speed.

    Args:
        inputs:    list of file paths (JSON/JSONL) if is_paths, else a list of
                   already-parsed record lists / dicts.
        out_path:  destination .parquet
        workers:   decode parallelism (0 = cpu-1)
        batch_rows: rows per Parquet row-group flush
        is_paths:  True → inputs are file paths to decode in parallel

    Returns { files, rows, elapsed_sec, rows_per_sec, out_path }.
    """
    import time
    import pyarrow as pa
    import pyarrow.parquet as pq

    workers = workers or max(1, (os.cpu_count() or 2) - 1)
    started = time.time()
    writer = None
    buffer = []
    total_rows = 0
    n_inputs = 0

    def flush(batch):
        nonlocal writer
        if not batch:
            return
        table = pa.Table.from_pylist(batch)
        if writer is None:
            # unify schema loosely by casting everything to string-friendly Arrow
            writer_schema = table.schema
            _open(writer_schema)
        else:
            table = table.cast(writer.schema, safe=False) if _compatible(table, writer) else _realign(table, writer)
        writer.write_table(table)

    def _open(schema):
        nonlocal writer
        writer = pq.ParquetWriter(out_path, schema, compression="zstd")

    def _compatible(table, w):
        return table.schema.names == w.schema.names

    def _realign(table, w):
        # add missing columns as null, drop extras, order to writer schema
        cols = {}
        for name in w.schema.names:
            if name in table.schema.names:
                cols[name] = table.column(name)
            else:
                cols[name] = pa.nulls(table.num_rows)
        return pa.table(cols, schema=w.schema)

    def consume(records):
        nonlocal buffer, total_rows
        for r in records:
            if isinstance(r, dict):
                buffer.append(r)
        while len(buffer) >= batch_rows:
            flush(buffer[:batch_rows])
            total_rows += batch_rows
            buffer = buffer[batch_rows:]

    if is_paths:
        with ProcessPoolExecutor(max_workers=workers) as ex:
            for recs in ex.map(_decode_file, inputs, chunksize=64):
                n_inputs += 1
                consume(recs)
    else:
        for item in inputs:
            n_inputs += 1
            consume(_records_of(item) if not isinstance(item, list) else item)

    if buffer:
        flush(buffer)
        total_rows += len(buffer)
    if writer:
        writer.close()

    elapsed = round(time.time() - started, 2)
    return {"files": n_inputs, "rows": total_rows, "out_path": out_path,
            "workers": workers, "elapsed_sec": elapsed,
            "rows_per_sec": round(total_rows / elapsed) if elapsed else None,
            "datasets_per_sec": round(n_inputs / elapsed) if elapsed else None}


def bulk_ingest_glob(pattern: str, out_path: str, **kw) -> dict:
    """Convenience: ingest every JSON file matching a glob into one Parquet."""
    paths = sorted(glob.glob(pattern))
    return bulk_ingest(paths, out_path, is_paths=True, **kw)


def available() -> dict:
    out = {}
    for m in ("pyarrow", "simdjson", "orjson"):
        try:
            __import__(m)
            out[m] = True
        except Exception:
            out[m] = False
    return out
