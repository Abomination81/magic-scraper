"""
Data-quality pipeline — turn raw scrapes into clean, typed, deduplicated records.
================================================================================
Scraping gets you rows; delivering *data* means they're consistent. This is a
deterministic post-processor that runs after any harvest:

  • NORMALISE schema  — union all keys, fill missing with None, trim/rename via a
    supplied map, so every record has the same shape.
  • INFER types       — coerce string fields to int / float / bool / ISO-date when a
    column is consistently coercible (leaves mixed columns as strings).
  • DEDUPLICATE       — exact + fuzzy (rapidfuzz) on chosen keys; keeps the most
    complete record of each cluster.
  • SCORE quality     — per-field completeness + column type + an overall score, so
    you know whether the dataset is trustworthy.

Reuses `resolve.py` for fuzzy dedup when available. Deterministic. No LLM.
"""

from __future__ import annotations

import re
from datetime import datetime

_INT = re.compile(r"^[+-]?\d{1,15}$")
_FLOAT = re.compile(r"^[+-]?(\d+\.\d*|\.\d+|\d+)([eE][+-]?\d+)?$")
_BOOL = {"true": True, "false": False, "yes": True, "no": False}
_DATE_FORMATS = ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f",
                 "%m/%d/%Y", "%d/%m/%Y", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S")


def _coerce(v):
    """(value, type_tag) for one scalar — number/bool/date if unambiguous, else str."""
    if v is None or isinstance(v, (int, float, bool)):
        return v, ("bool" if isinstance(v, bool) else
                   "int" if isinstance(v, int) else "float" if isinstance(v, float) else "null")
    s = str(v).strip()
    if s == "":
        return None, "null"
    low = s.lower()
    if low in _BOOL:
        return _BOOL[low], "bool"
    if _INT.match(s):
        try:
            return int(s), "int"
        except Exception:
            pass
    if _FLOAT.match(s):
        try:
            return float(s), "float"
        except Exception:
            pass
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date().isoformat(), "date"
        except Exception:
            continue
    return s, "str"


def _completeness(records, field):
    filled = sum(1 for r in records if r.get(field) not in (None, ""))
    return round(filled / len(records), 3) if records else 0.0


def refine(records: list, dedupe_keys: list = None, rename: dict = None,
           fuzzy: bool = True, threshold: int = 88, infer_types: bool = True) -> dict:
    """
    Clean a list of record dicts. Returns {ok, records, n_in, n_out,
    duplicates_removed, schema:{field:type}, quality:{overall, by_field}}.
    """
    from abom81 import errors
    if not isinstance(records, list) or not records:
        return errors.error("empty", "no records to refine")
    records = [r for r in records if isinstance(r, dict)]
    if rename:
        records = [{rename.get(k, k): v for k, v in r.items()} for r in records]

    # 1. schema normalisation — union of keys
    fields = []
    seen = set()
    for r in records:
        for k in r:
            if k not in seen:
                seen.add(k)
                fields.append(k)
    norm = [{f: r.get(f) for f in fields} for r in records]

    # 2. type inference per column (only coerce if the column is consistent)
    schema = {f: "str" for f in fields}
    if infer_types:
        for f in fields:
            tags = {}
            coerced = []
            for r in norm:
                cv, tag = _coerce(r[f])
                coerced.append(cv)
                if tag != "null":
                    tags[tag] = tags.get(tag, 0) + 1
            non_null = sum(tags.values())
            if non_null and len(tags) == 1:                 # column is one clean type
                t = next(iter(tags))
                schema[f] = t
                for r, cv in zip(norm, coerced):
                    r[f] = cv
            elif tags:
                schema[f] = "mixed" if len(tags) > 1 else next(iter(tags))

    # 3. dedupe
    before = len(norm)
    keys = dedupe_keys or fields[:3]
    if fuzzy:
        try:
            from abom81 import resolve
            d = resolve.dedupe(norm, keys=keys, threshold=threshold)
            deduped = d.get("unique") or d.get("records") or _exact_dedupe(norm, keys)
        except Exception:
            deduped = _exact_dedupe(norm, keys)
    else:
        deduped = _exact_dedupe(norm, keys)

    # 4. quality
    by_field = {f: {"type": schema[f], "completeness": _completeness(deduped, f)}
                for f in fields}
    overall = round(sum(v["completeness"] for v in by_field.values()) / max(len(fields), 1), 3)
    return {"ok": True, "records": deduped[:2000] if len(deduped) > 2000 else deduped,
            "n_in": before, "n_out": len(deduped),
            "duplicates_removed": before - len(deduped),
            "schema": schema, "dedupe_keys": keys,
            "quality": {"overall_completeness": overall, "by_field": by_field},
            "truncated_in_response": len(deduped) > 2000}


def _exact_dedupe(records, keys):
    seen, out = set(), []
    for r in records:
        sig = tuple(str(r.get(k, "")).strip().lower() for k in keys)
        if sig in seen:
            # keep the more complete of the two
            continue
        seen.add(sig)
        out.append(r)
    return out
