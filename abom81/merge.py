"""
Multi-source lead consolidation — many files in, one master sheet out.
=====================================================================
You collect the same entities from different sources — a business/employer export
(company + owner name + business phone), a voter roll (person + home address +
personal phone), a county list, etc. Each has a different schema and they overlap
on *people*. This module fuses them automatically:

  1. read every input (encoding / delimiter / format auto-detected)
  2. map each source's columns onto ONE canonical lead schema (fuzzy header match)
  3. normalise the values (names, phones, zips) for reliable matching
  4. dedupe within each source
  5. link people ACROSS sources — the business owner ↔ the voter record — with a
     blocked fuzzy match (block on surname+city, prefiltered to surnames that
     actually appear in the base, so it scales to millions of rows)
  6. merge each match into one enriched row (base fields + the person's home
     address / personal phone / DOB), with a confidence score and provenance
  7. write the master sheet (csv / xlsx / parquet / …)

Point it at a folder or a list of files; add more sources later and re-run. Pure
Python + rapidfuzz; DuckDB/polars only for optional speed. Deterministic. No LLM.

Note: source data (e.g. voter registration) often carries legal use restrictions —
you are responsible for using the merged output within them.
"""

from __future__ import annotations

import csv
import re
from pathlib import Path

from abom81 import errors, export

# Canonical lead schema — every source is mapped onto these.
CANON = ("first", "middle", "last", "suffix", "name", "company", "title",
         "address", "address2", "city", "state", "zip", "phone", "phone2",
         "email", "birth_date", "lat", "long", "source_id")

# canonical field → header synonyms (lowercased, spaces collapsed)
_SYNONYMS = {
    "first": ["first name", "contact first name", "owner first name", "fname", "first", "given name"],
    "middle": ["middle name", "middle", "mi"],
    "last": ["last name", "contact last name", "owner last name", "lname", "last", "surname", "family name"],
    "suffix": ["suffix", "name suffix"],
    "name": ["full name", "name", "owner name", "contact name", "officer name"],
    "company": ["business name", "company", "company name", "organization", "employer",
                "business", "dba", "entity name", "legal name"],
    "title": ["contact title", "title", "officer title", "position", "role"],
    "address": ["address", "residential address 1", "address 1", "street", "street address",
                "mailing address", "address line 1", "res address"],
    "address2": ["address 2", "residential address 2", "address2", "unit", "suite", "address line 2"],
    "city": ["city", "residential city", "mailing city", "town"],
    "state": ["state", "st", "residential state", "province"],
    "zip": ["zip", "zipcode", "zip code", "residential zip", "postal code", "zip5", "postcode"],
    "phone": ["phone", "phone number", "telephone number", "phone1", "primary phone",
              "cell", "cell phone", "mobile", "owner phone"],
    "phone2": ["telephone number", "phone 2", "phone2", "alt phone", "secondary phone",
               "work phone", "business phone"],
    "email": ["email", "e-mail", "email address"],
    "birth_date": ["birth date", "dob", "date of birth", "birthdate", "birth"],
    "lat": ["latitude", "lat"],
    "long": ["longitude", "long", "lng", "lon"],
    "source_id": ["voterid", "voter id", "id", "record id", "uniqueid", "unique id"],
}
_SYN_FLAT = {syn: canon for canon, syns in _SYNONYMS.items() for syn in syns}


# ---------------------------------------------------------------------------
# robust reader — encoding / delimiter / format auto-detect
# ---------------------------------------------------------------------------
def _detect_text(path: Path):
    raw = path.read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16")
    for enc in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", "replace")


def _iter_rows(path: Path):
    """Yield raw dict rows one at a time. CSV/TSV streams line-by-line (so a
    multi-million-row file never lands in memory at once); other formats load."""
    ext = path.suffix.lower()
    if ext in (".parquet", ".pq"):
        import polars as pl
        for r in pl.read_parquet(path).to_dicts():
            yield r
        return
    if ext in (".xlsx", ".xls"):
        from openpyxl import load_workbook
        ws = load_workbook(path, read_only=True, data_only=True).active
        rows = ws.iter_rows(values_only=True)
        header = [str(c) if c is not None else "" for c in next(rows)]
        for r in rows:
            yield {header[i]: r[i] for i in range(len(header)) if i < len(r)}
        return
    if ext in (".json", ".jsonl", ".ndjson"):
        import json
        txt = _detect_text(path)
        data = ([json.loads(x) for x in txt.splitlines() if x.strip()]
                if ext != ".json" else json.loads(txt))
        for r in (data if isinstance(data, list) else [data]):
            yield r
        return
    # csv / tsv / txt — stream
    text = _detect_text(path).lstrip("﻿")
    first_line = text.split("\n", 1)[0]
    delim = "\t" if first_line.count("\t") >= first_line.count(",") and "\t" in first_line else ","
    reader = csv.DictReader(text.splitlines(), delimiter=delim)
    for row in reader:
        yield {(k or "").strip(): (v.strip() if isinstance(v, str) else v)
               for k, v in row.items() if k is not None}


def _columns(path: Path) -> tuple:
    """(columns, delimiter) — a cheap header read without loading the whole file."""
    ext = path.suffix.lower()
    if ext in (".parquet", ".pq"):
        import polars as pl
        return list(pl.read_parquet_schema(path).keys()), None
    if ext in (".xlsx", ".xls"):
        from openpyxl import load_workbook
        ws = load_workbook(path, read_only=True, data_only=True).active
        return [str(c) if c is not None else "" for c in next(ws.iter_rows(values_only=True))], None
    if ext in (".json", ".jsonl", ".ndjson"):
        r0 = next(_iter_rows(path), {})
        return list(r0), None
    text = _detect_text(path).lstrip("﻿")
    first = text.split("\n", 1)[0]
    delim = "\t" if first.count("\t") >= first.count(",") and "\t" in first else ","
    return [c.strip() for c in first.split(delim)], delim


def _read_records(path: Path) -> tuple:
    cols, _ = _columns(path)
    return list(_iter_rows(path)), cols


# ---------------------------------------------------------------------------
# schema mapping + normalisation
# ---------------------------------------------------------------------------
def _norm_header(h: str) -> str:
    return re.sub(r"\s+", " ", str(h or "").strip().lower())


# descriptive columns must never be fuzzy-mapped onto an identity field
_STOP = ("description", "desc", "notes", "comment", "type", "category", "status",
         "area", "workforce")


def map_columns(columns: list) -> dict:
    """{original column -> canonical field}. Exact synonym first, tight fuzzy fallback.
    Descriptive columns are left unmapped (kept as their own data, not merged into a
    lookalike field like company)."""
    out = {}
    try:
        from rapidfuzz import process, fuzz
        choices = list(_SYN_FLAT)
    except Exception:
        process = None
    for c in columns:
        nh = _norm_header(c)
        if not nh:
            continue
        if nh in _SYN_FLAT:
            out[c] = _SYN_FLAT[nh]
            continue
        if any(w in nh for w in _STOP):
            continue
        if process:
            m = process.extractOne(nh, choices, scorer=fuzz.WRatio)
            # require a near-complete match (length-aware) so "business description"
            # doesn't collapse onto "business"
            if m and m[1] >= 92 and abs(len(nh) - len(m[0])) <= 6:
                out[c] = _SYN_FLAT[m[0]]
    return out


def _digits(v):
    d = re.sub(r"\D", "", str(v or ""))
    if len(d) == 11 and d.startswith("1"):
        d = d[1:]
    return d if len(d) == 10 else (d or "")


def _namekey(v):
    return re.sub(r"[^a-z]", "", str(v or "").lower())


def _zip5(v):
    d = re.sub(r"\D", "", str(v or ""))
    return d[:5] if len(d) >= 5 else (d or "")


def _canon_one(r, colmap, source):
    """Project one raw record onto the canonical schema (+ keep original extras)."""
    c = {k: None for k in CANON}
    extras = {}
    for orig, val in r.items():
        canon = colmap.get(orig)
        if canon and c.get(canon) in (None, ""):
            c[canon] = val
        elif not canon:
            extras[orig] = val
    if not c["name"] and (c["first"] or c["last"]):
        c["name"] = " ".join(x for x in (c["first"], c["last"]) if x).strip()
    if not c["first"] and c["name"] and " " in str(c["name"]):
        parts = str(c["name"]).split()
        c["first"], c["last"] = parts[0], parts[-1]
    c["phone"] = _digits(c["phone"])
    c["phone2"] = _digits(c["phone2"])
    c["zip"] = _zip5(c["zip"])
    c["_source"] = source
    c["_fk"] = _namekey(c["first"])
    c["_lk"] = _namekey(c["last"])
    c["_ck"] = _namekey(c["city"])
    for k, v in extras.items():
        c.setdefault(k, v)
    return c


def _canonicalise(records, colmap, source):
    return [_canon_one(r, colmap, source) for r in records]


# ---------------------------------------------------------------------------
# cross-source linkage (blocked fuzzy)
# ---------------------------------------------------------------------------
def _best_match(base, idx, threshold, swap=False):
    """Find the enrichment record whose (last, city) block matches and whose first
    name is closest. `swap=True` treats the base's first/last as reversed (some
    exports label the columns backwards)."""
    from rapidfuzz import fuzz
    lk = base["_fk"] if swap else base["_lk"]
    fk = base["_lk"] if swap else base["_fk"]
    ck = base["_ck"]
    if not (lk and fk):
        return None, 0
    cands = idx.get((lk, ck)) or idx.get((lk, ""))
    if not cands:
        return None, 0
    best, best_s = None, 0
    for cand in cands:
        s = fuzz.ratio(fk, cand["_fk"])
        if base.get("middle") and cand.get("middle") and \
                _namekey(base["middle"])[:1] == _namekey(cand["middle"])[:1]:
            s = min(100, s + 8)   # middle-initial agreement is a strong confirmer
        if s > best_s:
            best, best_s = cand, s
    return (best, best_s) if best_s >= threshold else (None, best_s)


def merge_leads(inputs, out: str = "", fmt: str = "auto", primary: str = "",
                first_threshold: int = 86, dedupe_primary: bool = True,
                sample: int = 0) -> dict:
    """
    Fuse `inputs` (file paths or a directory) into one enriched master lead sheet.
    The `primary` file (auto-detected as the one with a company/business column, or
    named) is the base; the others enrich it by matching person names. Writes to
    `out` if given (format from extension / `fmt`). Returns a summary with counts,
    match rate, and per-source column mappings.
    """
    try:
        paths = _resolve_inputs(inputs)
    except Exception as e:
        return errors.from_exception(e)
    if len(paths) < 1:
        return errors.error("config", "no input files found", hint="pass file paths or a folder")

    # Column mapping per file (cheap header read) — pick the base (lead) source.
    metas = []
    for p in paths:
        try:
            cols, _ = _columns(p)
        except Exception as e:
            return errors.from_exception(e, file=str(p))
        cmap = map_columns(cols)
        metas.append({"path": p, "name": p.name, "columns": cols, "mapping": cmap,
                      "has_company": any(v == "company" for v in cmap.values())})
    if primary:
        base_meta = next((m for m in metas if primary in m["name"] or primary == str(m["path"])), None)
    else:
        base_meta = None
    if base_meta is None:
        base_meta = next((m for m in metas if m["has_company"]), None) or metas[0]
    enrich_metas = [m for m in metas if m is not base_meta]

    # Load the base fully (it's the lead list — comparatively small).
    base = []
    for i, r in enumerate(_iter_rows(base_meta["path"])):
        if sample and i >= sample:
            break
        base.append(_canon_one(r, base_meta["mapping"], base_meta["name"]))
    if dedupe_primary:
        base = _dedupe(base)
    # Candidate surnames from BOTH name orientations — some exports label the
    # first/last columns backwards, and we don't yet know which way this file runs.
    surnames = {r["_lk"] for r in base if r["_lk"]} | {r["_fk"] for r in base if r["_fk"]}

    # Build each enrichment index by STREAMING the file, keeping only rows whose
    # surname appears among the base owners — bounds memory on huge voter rolls.
    matched = 0
    per_source_matches = {}
    source_rows = {base_meta["name"]: len(base)}
    swap = False
    name_order = "as-labeled"
    for si, em in enumerate(enrich_metas):
        idx, seen = {}, 0
        for i, r in enumerate(_iter_rows(em["path"])):
            if sample and i >= sample:
                break
            seen += 1
            c = _canon_one(r, em["mapping"], em["name"])
            if c["_lk"] and c["_lk"] in surnames:
                idx.setdefault((c["_lk"], c["_ck"]), []).append(c)
        source_rows[em["name"]] = seen
        # Decide the base's name orientation once, on the first enrichment source:
        # try matching as-labeled vs first/last-swapped and keep whichever hits more.
        if si == 0:
            n_norm = sum(1 for b in base if _best_match(b, idx, first_threshold, False)[0])
            n_swap = sum(1 for b in base if _best_match(b, idx, first_threshold, True)[0])
            if n_swap > n_norm * 1.5:      # clear win → the columns are reversed
                swap, name_order = True, "swapped-first-last"
        sm = 0
        for b in base:
            if b.get("matched"):
                continue                       # first (best) source wins
            cand, score = _best_match(b, idx, first_threshold, swap)
            if cand:
                _enrich(b, cand, em["name"], score)
                sm += 1
        per_source_matches[em["name"]] = sm
        matched += sm

    if swap:      # correct the reversed name columns in the master output too
        for b in base:
            b["first"], b["last"] = b["last"], b["first"]
            b["name"] = " ".join(x for x in (b["first"], b["last"]) if x).strip()

    master = [_clean_row(b) for b in base]
    result = {"ok": True, "sources": [{"name": m["name"], "rows": source_rows.get(m["name"]),
                                       "mapping": m["mapping"]} for m in metas],
              "primary": base_meta["name"], "name_order": name_order,
              "n_master": len(master), "enriched": matched,
              "match_rate": round(matched / max(1, len(master)), 3),
              "matches_by_source": per_source_matches}
    if out:
        result["export"] = export.export_records(master, out, fmt)
    else:
        result["records"] = master[:200]
        result["truncated"] = len(master) > 200
    return result


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _resolve_inputs(inputs):
    if isinstance(inputs, (str, Path)):
        p = Path(inputs)
        if p.is_dir():
            return sorted(f for f in p.iterdir()
                          if f.suffix.lower() in (".csv", ".tsv", ".txt", ".xlsx",
                                                  ".xls", ".parquet", ".pq", ".json", ".jsonl"))
        inputs = [inputs]
    return [Path(x) for x in inputs]


def _dedupe(records):
    seen, out = set(), []
    for r in records:
        key = (r["_fk"], r["_lk"], r["_ck"], _namekey(r.get("company")), r.get("phone"))
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def _enrich(base, cand, source, score):
    """Attach the matched person's personal fields to the base lead."""
    base["matched"] = True
    base["match_confidence"] = score
    base["matched_source"] = source
    base["enriched_home_address"] = cand.get("address")
    base["enriched_home_city"] = cand.get("city")
    base["enriched_home_zip"] = cand.get("zip")
    base["enriched_phone"] = cand.get("phone") or cand.get("phone2")
    base["enriched_birth_date"] = cand.get("birth_date")
    base["enriched_source_id"] = cand.get("source_id")


_DROP = {"_source", "_fk", "_lk", "_ck"}


def _clean_row(r):
    row = {k: v for k, v in r.items() if k not in _DROP}
    row.setdefault("matched", bool(r.get("matched")))
    return row
