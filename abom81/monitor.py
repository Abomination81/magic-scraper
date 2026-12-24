"""
Change monitoring — turn a scraper into a living, diffing dataset.
=================================================================
Inspired by changedetection.io, but record-aware instead of raw-text-diff: it
snapshots the *rows* a scraper returns and reports exactly which records were
ADDED, REMOVED, or CHANGED since last run — the difference between "I scraped a
page" and "3 new permits were filed and 1 changed status overnight."

Snapshots are keyed by a stable record key (auto-detected id-like field, else a
content hash). Diffs can fire a notification (webhook or file). Deterministic.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path

import orjson

from abom81.config import settings

_SNAP_DIR = settings.knowledge_dir.parent / "snapshots"
_SNAP_DIR.mkdir(parents=True, exist_ok=True)

# Field-name hints for auto-detecting a stable record key.
_KEY_HINTS = ("unique_key", "objectid", "id", "uid", "guid", "permit", "case",
              "number", "no", "record", "key", "reference", "ref")


def _snap_path(name: str) -> Path:
    safe = name.replace("/", "_").replace(".", "_")
    return _SNAP_DIR / f"{safe}.json"


def detect_key(records: list[dict]) -> str | None:
    """Pick a field that uniquely identifies a record, if one exists."""
    if not records:
        return None
    fields = list(records[0].keys())
    # prefer id-like names whose values are unique across the sample
    scored = []
    n = len(records)
    for f in fields:
        vals = [str(r.get(f, "")) for r in records]
        uniq = len(set(vals))
        name_bonus = 3 if any(h in f.lower() for h in _KEY_HINTS) else 0
        if uniq == n:  # perfectly unique
            scored.append((uniq / n + name_bonus, f))
    if scored:
        scored.sort(reverse=True)
        return scored[0][1]
    return None


def _record_hash(rec: dict) -> str:
    return hashlib.sha1(orjson.dumps(rec, option=orjson.OPT_SORT_KEYS)).hexdigest()[:16]


def _index(records: list[dict], key: str | None) -> dict:
    """Map record-key → record. Falls back to a content hash when no key."""
    idx = {}
    for r in records:
        k = str(r.get(key)) if key and key in r else _record_hash(r)
        idx[k] = r
    return idx


def diff(old: list[dict], new: list[dict], key: str | None = None) -> dict:
    """Compute added / removed / changed between two record sets."""
    key = key or detect_key(new) or detect_key(old)
    oi, ni = _index(old, key), _index(new, key)
    old_keys, new_keys = set(oi), set(ni)

    added = [ni[k] for k in new_keys - old_keys]
    removed = [oi[k] for k in old_keys - new_keys]
    changed = []
    for k in old_keys & new_keys:
        if _record_hash(oi[k]) != _record_hash(ni[k]):
            deltas = {f: {"old": oi[k].get(f), "new": ni[k].get(f)}
                      for f in set(oi[k]) | set(ni[k])
                      if oi[k].get(f) != ni[k].get(f)}
            changed.append({"key": k, "changes": deltas})

    return {
        "key_field": key,
        "added": added,
        "removed": removed,
        "changed": changed,
        "counts": {"added": len(added), "removed": len(removed),
                   "changed": len(changed), "unchanged": len(old_keys & new_keys) - len(changed)},
        "has_changes": bool(added or removed or changed),
    }


def snapshot_and_diff(name: str, records: list[dict], key: str | None = None,
                      save: bool = True) -> dict:
    """
    Compare `records` against the last stored snapshot for `name`, then (if save)
    store the new snapshot. First run establishes a baseline (no changes).
    """
    path = _snap_path(name)
    previous = None
    if path.exists():
        try:
            previous = orjson.loads(path.read_bytes())
        except Exception:
            previous = None

    key = key or detect_key(records)
    if previous is None:
        result = {
            "name": name, "first_run": True, "baseline_records": len(records),
            "key_field": key, "has_changes": False,
            "note": "Baseline snapshot established. Future runs will diff against this.",
        }
    else:
        d = diff(previous.get("records", []), records, key or previous.get("key_field"))
        result = {"name": name, "first_run": False, "key_field": d["key_field"],
                  **{k: d[k] for k in ("counts", "has_changes")},
                  # trim payloads for the response
                  "added": d["added"][:25], "removed": d["removed"][:25],
                  "changed": d["changed"][:25],
                  "previous_snapshot_at": previous.get("captured_at")}

    if save:
        path.write_bytes(orjson.dumps({
            "name": name, "key_field": key,
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "records": records,
        }, option=orjson.OPT_INDENT_2))
        result["snapshot_saved"] = True
    return result


def notify(webhook_url: str, payload: dict) -> dict:
    """Fire a change notification to a webhook (or write to a file:// path)."""
    if webhook_url.startswith("file://"):
        p = Path(webhook_url[7:])
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a") as f:
            f.write(orjson.dumps(payload).decode() + "\n")
        return {"delivered": True, "sink": "file"}
    try:
        import httpx
        r = httpx.post(webhook_url, json=payload, timeout=15)
        return {"delivered": r.status_code < 400, "status": r.status_code}
    except Exception as e:
        return {"delivered": False, "error": str(e)}


def list_snapshots() -> list[dict]:
    out = []
    for p in sorted(_SNAP_DIR.glob("*.json")):
        try:
            data = orjson.loads(p.read_bytes())
            out.append({"name": data.get("name", p.stem),
                        "records": len(data.get("records", [])),
                        "key_field": data.get("key_field"),
                        "captured_at": data.get("captured_at")})
        except Exception:
            continue
    return out
