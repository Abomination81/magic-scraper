"""
Selectorless extraction — learn records from structure, not fragile selectors.
=============================================================================
The #1 reason scrapers break is hand-written CSS/XPath selectors that rot when a
site is redesigned. This module extracts tabular/record data with NO selectors by
mining the DOM for the dominant REPEATING STRUCTURE (the "record set"), then
deriving a stable, reusable extraction RULE.

Two modes:
  1. mine_records(html)                 — zero-config: find the biggest repeating
                                          block (table rows, cards, list items…)
  2. mine_records(html, examples=[...]) — learn-from-example: given a couple of
                                          known values, lock onto the record set
                                          that contains them (à la autoscraper).

The derived rule is structural (tag + class signature + relative field paths), so
it survives cosmetic redesigns far better than a CSS selector. Rules are stored
in memory and re-applied by generated scrapers via apply_rule().

Deterministic. No LLM. Uses selectolax (fast, lexbor).
"""

from __future__ import annotations

from collections import defaultdict, Counter

try:
    from selectolax.parser import HTMLParser
except Exception:  # pragma: no cover
    HTMLParser = None


def _sig(node) -> str:
    """Structural signature of an element: tag + sorted class list."""
    tag = node.tag or ""
    classes = (node.attributes.get("class") or "").split()
    return tag + ("." + ".".join(sorted(classes)) if classes else "")


def _descendants(node):
    """Depth-first descendants BOUNDED to this node's subtree (.iter = direct kids)."""
    stack = list(node.iter(include_text=False))
    while stack:
        n = stack.pop(0)
        yield n
        stack[:0] = list(n.iter(include_text=False))


def _leaf_texts(record):
    """
    Yield (field_key, text) for meaningful leaf nodes within a record. The key is
    the node's own structural signature (tag.class); repeated signatures get an
    occurrence suffix so distinct fields stay distinct.
    """
    out = []
    seen = Counter()
    for node in _descendants(record):
        txt = (node.text(deep=False) or "").strip()
        if txt and len(txt) < 400:
            key = _sig(node)
            seen[key] += 1
            if seen[key] > 1:
                key = f"{key}#{seen[key]}"
            out.append((key, txt))
        href = node.attributes.get("href") if node.attributes else None
        if href:
            # Repeated same-class links need separate paths just like their labels.
            key = _sig(node)
            seen[key + "@href"] += 1
            ordinal = seen[key + "@href"]
            if ordinal > 1:
                key += f"#{ordinal}"
            out.append((key + "@href", href))
    return out


def mine_records(html: str, examples: list[str] | None = None,
                 min_records: int = 3) -> dict:
    """
    Extract records by mining the dominant repeating structure.

    Returns:
        {
          records: [ {field: value, ...}, ... ],
          rule: { mode, container_sig, record_sig, field_paths, headers },
          count, confidence, method
        }
    """
    if HTMLParser is None:
        return {"records": [], "rule": {}, "count": 0, "confidence": 0.0,
                "error": "selectolax not installed"}

    tree = HTMLParser(html)

    # --- Fast path: real HTML tables (explicit → accept as few as 2 data rows) ---
    table_result = _mine_table(tree, examples)
    if table_result and len(table_result["records"]) >= 2:
        return table_result

    # --- General path: dominant repeating sibling group ---
    best = None  # (score, container, record_sig, records)
    for container in tree.css("*"):
        direct = list(container.iter(include_text=False))  # direct children
        if len(direct) < min_records:
            continue
        sig_groups = defaultdict(list)
        for c in direct:
            sig_groups[_sig(c)].append(c)
        for sig, group in sig_groups.items():
            if len(group) < min_records:
                continue
            avg_text = sum(len((g.text() or "")) for g in group) / len(group)
            if avg_text < 5:  # skip near-empty repeated shells (nav dots etc.)
                continue
            score = len(group) * (avg_text ** 0.5)
            # example bonus: the group must contain the example values
            if examples:
                joined = " ".join((g.text() or "") for g in group).lower()
                hit = sum(1 for ex in examples if str(ex).lower() in joined)
                if hit == 0:
                    continue
                score *= (1 + hit)
            if best is None or score > best[0]:
                best = (score, container, sig, group)

    if not best:
        return {"records": [], "rule": {}, "count": 0, "confidence": 0.0,
                "method": "none"}

    _, container, record_sig, group = best
    # Divisions and categories often repeat the same list in sibling panels.
    if "." in record_sig and "." in _sig(container):
        siblings = []
        for panel in tree.css("*"):
            if _sig(panel) != _sig(container):
                continue
            peers = [child for child in panel.iter(include_text=False) if _sig(child) == record_sig]
            if len(peers) >= min_records:
                siblings.extend(peers)
        if len(siblings) > len(group):
            group = siblings
    # Build records + collect a consistent field-path set
    raw = [dict(_leaf_texts(rec)) for rec in group]
    path_freq = Counter()
    for r in raw:
        path_freq.update(r.keys())
    # keep paths present in a majority of records → stable columns
    stable_paths = [p for p, c in path_freq.items() if c >= max(2, len(raw) // 2)]
    labels = _label_paths(stable_paths)

    records = []
    for r in raw:
        row = {}
        for path in stable_paths:
            if path in r:
                row[labels[path]] = r[path]
        if row:
            records.append(row)

    confidence = min(1.0, 0.4 + 0.1 * len(stable_paths) + 0.01 * len(records))
    return {
        "records": records,
        "rule": {
            "mode": "repeat",
            "container_sig": _sig(container),
            "record_sig": record_sig,
            "field_paths": stable_paths,
            "labels": labels,
        },
        "count": len(records),
        "confidence": round(confidence, 2),
        "method": "example" if examples else "structure",
    }


def _mine_table(tree, examples):
    tables = tree.css("table")
    best = None
    for t in tables:
        rows = t.css("tr")
        if len(rows) < 3:
            continue
        headers = [th.text(strip=True) for th in t.css("th") if th.text(strip=True)]
        body_rows = []
        for tr in rows:
            cells = [td.text(strip=True) for td in tr.css("td")]
            if cells:
                body_rows.append(cells)
        if not body_rows:
            continue
        if examples:
            joined = " ".join(" ".join(r) for r in body_rows).lower()
            if not any(str(ex).lower() in joined for ex in examples):
                continue
        score = len(body_rows) * (len(body_rows[0]) if body_rows else 1)
        if best is None or score > best[0]:
            best = (score, headers, body_rows)
    if not best:
        return None
    _, headers, body_rows = best
    width = max(len(r) for r in body_rows)
    if not headers or len(headers) != width:
        headers = [f"col_{i}" for i in range(width)]
    records = []
    for r in body_rows:
        row = {headers[i]: v for i, v in enumerate(r) if i < len(headers)}
        if any(row.values()):
            records.append(row)
    return {
        "records": records,
        "rule": {"mode": "table", "headers": headers},
        "count": len(records),
        "confidence": 0.9,
        "method": "table",
    }


def _label_paths(paths: list[str]) -> dict:
    """Turn opaque structural paths into readable-ish, unique field labels."""
    labels, used = {}, set()
    for p in paths:
        seg = p.split(">")[-1].split("@")[0].split("#")[0]
        # prefer the most-specific class name; fall back to the tag
        base = seg.split(".")[-1] if "." in seg else seg
        base = base or "field"
        if p.endswith("@href"):
            base += "_link"
        name, i = base, 2
        while name in used:
            name = f"{base}_{i}"
            i += 1
        used.add(name)
        labels[p] = name
    return labels


def apply_rule(html: str, rule: dict) -> list[dict]:
    """Re-apply a previously mined rule to fresh HTML (used by generated scrapers)."""
    if HTMLParser is None or not rule:
        return []
    tree = HTMLParser(html)
    if rule.get("mode") == "table":
        headers = rule.get("headers", [])
        out = []
        for t in tree.css("table"):
            rows = t.css("tr")
            if len(rows) < 3:
                continue
            for tr in rows:
                cells = [td.text(strip=True) for td in tr.css("td")]
                if not cells:
                    continue
                row = {headers[i] if i < len(headers) else f"col_{i}": v
                       for i, v in enumerate(cells)}
                if any(row.values()):
                    out.append(row)
            if out:
                return out
        return out
    # repeat mode
    record_sig = rule.get("record_sig")
    labels = rule.get("labels", {})
    paths = rule.get("field_paths", [])
    out = []
    for node in tree.css("*"):
        if _sig(node) != record_sig:
            continue
        leaf = dict(_leaf_texts(node))
        row = {labels.get(p, p): leaf[p] for p in paths if p in leaf}
        if row:
            out.append(row)
    return out
