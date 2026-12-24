"""
Native export — turn scraped records into a file in any common format.
======================================================================
Every path in the toolbox produces the same shape: a list of dict records. This
module is the one place that writes them to disk, so "download what I scraped"
is a single call regardless of where the rows came from (pull / crawl / extract /
a reverse-engineered API).

Formats:
  • csv, tsv, json, jsonl   — stdlib only, always available, streamed to disk
  • parquet                 — columnar (pyarrow/polars); the `data` extra
  • xlsx                    — Excel (openpyxl); the `data` extra. Auto-splits across
                              sheets past Excel's 1,048,576-row limit.

Heterogeneous records are handled: columns are the union of all keys (first-seen
order), missing cells are null/blank, and nested dict/list values are JSON-encoded
for the tabular formats (kept native for json/jsonl). Large sets stream rather than
materialising a second copy where the format allows. Deterministic. No LLM.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

from abom81 import errors

# path suffix → canonical format
_EXT = {".csv": "csv", ".tsv": "tsv", ".json": "json", ".jsonl": "jsonl",
        ".ndjson": "jsonl", ".parquet": "parquet", ".pq": "parquet",
        ".xlsx": "xlsx", ".xls": "xlsx"}
FORMATS = ("csv", "tsv", "json", "jsonl", "parquet", "xlsx")
_XLSX_MAX_ROWS = 1_048_576   # Excel hard limit incl. header


def available() -> dict:
    """Which formats can actually be written in this environment."""
    import importlib.util as u
    have = lambda m: u.find_spec(m) is not None  # noqa: E731
    columnar = have("pyarrow") or have("polars")
    return {"csv": True, "tsv": True, "json": True, "jsonl": True,
            "parquet": columnar, "xlsx": have("openpyxl")}


def _fmt_for(path: str, fmt: str) -> str:
    if fmt and fmt != "auto":
        return fmt.lower().lstrip(".")
    return _EXT.get(Path(path).suffix.lower(), "")


def _columns(records) -> list:
    """Union of keys across all records, in first-seen order."""
    cols, seen = [], set()
    for r in records:
        if isinstance(r, dict):
            for k in r:
                if k not in seen:
                    seen.add(k)
                    cols.append(k)
    return cols


def _scalar(v):
    """Flatten nested/complex values for tabular formats; leave scalars alone."""
    if v is None or isinstance(v, (str, int, float, bool)):
        return v
    try:
        return json.dumps(v, ensure_ascii=False, default=str)
    except Exception:
        return str(v)


def export_records(records, path: str, fmt: str = "auto",
                   sheet_name: str = "data") -> dict:
    """
    Write `records` (list of dicts) to `path`. Format from `fmt` or the path suffix.
    Returns {ok, path, format, rows, columns, bytes} or a structured error.
    """
    if not isinstance(records, list):
        return errors.error("config", "records must be a list of dicts")
    fmt = _fmt_for(path, fmt)
    if fmt not in FORMATS:
        return errors.error("config", f"unknown/unsupported format for {path!r}",
                            hint=f"use one of {', '.join(FORMATS)}")
    avail = available()
    if not avail.get(fmt):
        extra = "data" if fmt in ("parquet", "xlsx") else "?"
        return errors.error("dependency", f"{fmt} export needs an optional package",
                            hint=f"pip install -e '.[{extra}]'" if extra != "?" else "")
    p = Path(path)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        cols = _columns(records)
        writer = _WRITERS[fmt]
        writer(records, p, cols, sheet_name)
        size = p.stat().st_size if p.exists() else 0
        return {"ok": True, "path": str(p), "format": fmt, "rows": len(records),
                "columns": len(cols), "bytes": size,
                "note": (f"{len(records):,} rows → {fmt} ({size:,} bytes)")}
    except Exception as e:
        return errors.from_exception(e, path=str(p), format=fmt)


# ---------------------------------------------------------------------------
# format writers — each streams to disk where the format allows
# ---------------------------------------------------------------------------
def _write_delim(records, p: Path, cols, sheet, delim=","):
    with open(p, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore", delimiter=delim)
        w.writeheader()
        for r in records:
            w.writerow({k: _scalar((r or {}).get(k)) for k in cols})


def _write_csv(records, p, cols, sheet):
    _write_delim(records, p, cols, sheet, ",")


def _write_tsv(records, p, cols, sheet):
    _write_delim(records, p, cols, sheet, "\t")


def _write_json(records, p, cols, sheet):
    try:
        import orjson
        p.write_bytes(orjson.dumps(records, option=orjson.OPT_INDENT_2, default=str))
    except Exception:
        p.write_text(json.dumps(records, ensure_ascii=False, default=str, indent=2))


def _write_jsonl(records, p, cols, sheet):
    try:
        import orjson
        with open(p, "wb") as f:
            for r in records:
                f.write(orjson.dumps(r, default=str) + b"\n")
    except Exception:
        with open(p, "w", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")


def _write_parquet(records, p, cols, sheet):
    # polars handles schema union + types cleanly; scalarise nested first so every
    # column is a flat type. Falls back to pyarrow if polars is absent.
    rows = [{k: _scalar(r.get(k)) for k in cols} for r in records] if records else []
    try:
        import polars as pl
        pl.DataFrame(rows, schema=cols if rows else None, infer_schema_length=None,
                     strict=False).write_parquet(p, compression="zstd")
    except Exception:
        import pyarrow as pa
        import pyarrow.parquet as pq
        cols_data = {c: [r.get(c) for r in rows] for c in cols}
        pq.write_table(pa.table(cols_data), p, compression="zstd")


def _write_xlsx(records, p, cols, sheet):
    from openpyxl import Workbook
    wb = Workbook(write_only=True)   # streaming — doesn't hold the whole book in RAM
    ws = wb.create_sheet(sheet)
    ws.append(cols)
    part, rows_on_sheet = 1, 1
    for r in records:
        if rows_on_sheet >= _XLSX_MAX_ROWS:        # past Excel's cap → new sheet
            part += 1
            ws = wb.create_sheet(f"{sheet}_{part}")
            ws.append(cols)
            rows_on_sheet = 1
        ws.append([_scalar((r or {}).get(k)) for k in cols])
        rows_on_sheet += 1
    wb.save(p)


_WRITERS = {"csv": _write_csv, "tsv": _write_tsv, "json": _write_json,
            "jsonl": _write_jsonl, "parquet": _write_parquet, "xlsx": _write_xlsx}
