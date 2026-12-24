"""
Structured-HTML harvest — grab data that's already in the page for free.
========================================================================
A huge fraction of the web ships machine-readable data inline for SEO:
schema.org JSON-LD, microdata, RDFa, OpenGraph. Products, events, jobs, orgs,
articles, local businesses, datasets — all often fully structured already.

Pipeline order for any HTML page (fastest, cleanest first):
  1. extruct   — pull embedded JSON-LD / microdata / RDFa / OpenGraph  (exact, free)
  2. trafilatura — main-content + metadata extraction (best-in-class for articles)
  3. → fall back to selectorless DOM mining only if the above yield nothing

Deterministic. No LLM.
"""

from __future__ import annotations


def harvest(html: str, base_url: str = "") -> dict:
    """
    Extract all embedded structured data + clean main content from an HTML string.

    Returns:
        { json_ld, microdata, rdfa, opengraph, schema_types, records, content, metadata }
    """
    result = {"json_ld": [], "microdata": [], "rdfa": [], "opengraph": {},
              "schema_types": [], "records": [], "content": "", "metadata": {}}

    # --- extruct: embedded structured data ---
    try:
        import extruct
        data = extruct.extract(html, base_url=base_url or None,
                               syntaxes=["json-ld", "microdata", "rdfa", "opengraph"],
                               uniform=True)
        result["json_ld"] = data.get("json-ld", [])
        result["microdata"] = data.get("microdata", [])
        result["rdfa"] = data.get("rdfa", [])
        og = {}
        for item in data.get("opengraph", []):
            og.update(item.get("properties", {}) if isinstance(item, dict) else {})
        result["opengraph"] = og
        # collect schema.org @type values + flatten to records
        for block in result["json_ld"] + result["microdata"]:
            _collect(block, result)
    except Exception as e:
        result.setdefault("notes", []).append(f"extruct: {e}")

    # --- trafilatura: main content + metadata ---
    try:
        import trafilatura
        extracted = trafilatura.extract(html, include_tables=True, include_links=False,
                                        output_format="markdown", with_metadata=False)
        result["content"] = (extracted or "")[:100_000]
        meta = trafilatura.extract_metadata(html)
        if meta:
            keep = ("title", "author", "date", "sitename", "categories", "tags", "description")
            md = {}
            for k, v in meta.as_dict().items():
                if k in keep and isinstance(v, (str, list)) and len(v) > 0:
                    md[k] = v
            result["metadata"] = md
    except Exception as e:
        result.setdefault("notes", []).append(f"trafilatura: {e}")

    result["schema_types"] = sorted(set(result["schema_types"]))
    return result


def _collect(block, result):
    """Flatten schema.org objects into records + record their @type."""
    if isinstance(block, dict):
        t = block.get("@type") or block.get("type")
        if t:
            result["schema_types"].append(t if isinstance(t, str) else ",".join(t) if isinstance(t, list) else str(t))
        # a flat dict of scalar props is a usable record
        flat = {k: v for k, v in block.items()
                if not k.startswith("@") and isinstance(v, (str, int, float, bool))}
        if len(flat) >= 2:
            result["records"].append(flat)
        for v in block.values():
            _collect(v, result)
    elif isinstance(block, list):
        for v in block:
            _collect(v, result)


def available() -> dict:
    out = {}
    for mod in ("extruct", "trafilatura"):
        try:
            __import__(mod)
            out[mod] = True
        except Exception:
            out[mod] = False
    return out
