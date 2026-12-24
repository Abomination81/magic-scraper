"""
Entity resolution — dedupe & link records across sources into one clean dataset.
================================================================================
Scraping many sources yields the same entity spelled a dozen ways ("ACME Corp",
"Acme Corporation", "ACME CORP."). This canonicalizes them:

  • dedupe()        — fast, dependency-light fuzzy dedupe (RapidFuzz) for one batch
  • link_probabilistic() — Splink (Fellegi-Sunter, DuckDB) for millions of records
                      across sources, explainable match probabilities
  • map_schema()    — align arbitrary source columns to a canonical schema

Deterministic / statistical — no LLM. Runs locally (DuckDB, no GPU).
"""

from __future__ import annotations



# ---------------------------------------------------------------------------
# Fast fuzzy dedupe (RapidFuzz) — good default for a single scrape's output
# ---------------------------------------------------------------------------
def dedupe(records: list[dict], keys: list[str], threshold: float = 90.0) -> dict:
    """
    Deduplicate `records` by fuzzy-matching the concatenation of `keys`.

    Returns { unique, duplicate_groups, n_input, n_unique }. Uses RapidFuzz
    token-set ratio; threshold is 0-100 (higher = stricter).
    """
    from rapidfuzz import fuzz

    def sig(r):
        return " ".join(str(r.get(k, "")).strip().lower() for k in keys).strip()

    sigs = [sig(r) for r in records]
    unique_idx = []
    groups = []
    assigned = [False] * len(records)

    for i in range(len(records)):
        if assigned[i] or not sigs[i]:
            if not sigs[i]:
                assigned[i] = True
            continue
        # find all later records matching this one
        group = [i]
        assigned[i] = True
        for j in range(i + 1, len(records)):
            if assigned[j] or not sigs[j]:
                continue
            if fuzz.token_set_ratio(sigs[i], sigs[j]) >= threshold:
                group.append(j)
                assigned[j] = True
        unique_idx.append(i)
        if len(group) > 1:
            groups.append({"canonical": records[i], "duplicates": [records[k] for k in group[1:]],
                           "size": len(group)})

    return {
        "unique": [records[i] for i in unique_idx],
        "duplicate_groups": groups[:100],
        "n_input": len(records),
        "n_unique": len(unique_idx),
        "n_duplicates_removed": len(records) - len(unique_idx),
    }


# ---------------------------------------------------------------------------
# Probabilistic linkage at scale (Splink / DuckDB)
# ---------------------------------------------------------------------------
def link_probabilistic(records: list[dict], compare_cols: list[str],
                       blocking_col: str | None = None,
                       match_threshold: float = 0.9) -> dict:
    """
    Link/dedupe records with Splink's Fellegi-Sunter model (DuckDB backend).
    Scales to millions on one machine, returns explainable match probabilities.

    `compare_cols` = fields to compare (e.g. name, address, phone).
    `blocking_col` = a field to block on for efficiency (e.g. postcode/zip).
    """
    try:
        import duckdb  # noqa: F401
        from splink import Linker, DuckDBAPI, SettingsCreator, block_on
        import splink.comparison_library as cl
    except Exception as e:
        return {"error": f"splink unavailable: {e}",
                "hint": "pip install splink; or use dedupe() for smaller batches"}

    # give each record a stable id
    rows = []
    for i, r in enumerate(records):
        row = {"unique_id": i}
        for c in compare_cols:
            row[c] = str(r.get(c, "") or "")
        if blocking_col:
            row[blocking_col] = str(r.get(blocking_col, "") or "")
        rows.append(row)

    comparisons = []
    for c in compare_cols:
        try:
            comparisons.append(cl.NameComparison(c) if "name" in c.lower()
                               else cl.LevenshteinAtThresholds(c, [1, 3]))
        except Exception:
            comparisons.append(cl.ExactMatch(c))

    blocking = [block_on(blocking_col)] if blocking_col else [block_on(compare_cols[0])]
    settings = SettingsCreator(
        link_type="dedupe_only",
        blocking_rules_to_generate_predictions=blocking,
        comparisons=comparisons,
    )
    try:
        linker = Linker(rows, settings, db_api=DuckDBAPI())
        linker.training.estimate_probability_two_random_records_match(blocking, recall=0.9)
        linker.training.estimate_u_using_random_sampling(max_pairs=1e6)
        preds = linker.inference.predict(threshold_match_probability=match_threshold)
        df = preds.as_pandas_dataframe()
        pairs = [{"id_l": int(r.unique_id_l), "id_r": int(r.unique_id_r),
                  "probability": round(float(r.match_probability), 4)}
                 for r in df.itertuples()][:500]
        return {"n_records": len(records), "matched_pairs": len(pairs),
                "pairs": pairs, "threshold": match_threshold}
    except Exception as e:
        return {"error": f"splink linkage failed: {type(e).__name__}: {e}",
                "hint": "fall back to dedupe() for a fast fuzzy pass"}


# ---------------------------------------------------------------------------
# Schema mapping — align arbitrary columns to a canonical schema
# ---------------------------------------------------------------------------
def map_schema(source_fields: list[str], canonical: list[str],
               min_score: float = 60.0) -> dict:
    """
    Map arbitrary `source_fields` to a `canonical` schema by fuzzy name match.
    Returns {mapping: {source: canonical}, unmapped}. Deterministic (RapidFuzz).
    """
    from rapidfuzz import fuzz

    mapping, unmapped = {}, []
    for sf in source_fields:
        best, best_score = None, 0.0
        sf_norm = sf.lower().replace("_", " ").replace("-", " ")
        for cf in canonical:
            cf_norm = cf.lower().replace("_", " ").replace("-", " ")
            score = max(fuzz.token_set_ratio(sf_norm, cf_norm),
                        fuzz.partial_ratio(sf_norm, cf_norm))
            if score > best_score:
                best, best_score = cf, score
        if best and best_score >= min_score:
            mapping[sf] = best
        else:
            unmapped.append(sf)
    return {"mapping": mapping, "unmapped": unmapped}


def available() -> dict:
    out = {}
    for mod in ("rapidfuzz", "splink", "duckdb"):
        try:
            __import__(mod)
            out[mod] = True
        except Exception:
            out[mod] = False
    return out
