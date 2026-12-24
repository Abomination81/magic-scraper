"""
Incremental / diff scraping — on recurring harvests, fetch only what changed.
============================================================================
Re-scraping an entire source every run is wasteful and rude. This fetches only
new/changed data, two ways (universal, any site):

  1. HTTP-level: conditional GET (If-None-Match / If-Modified-Since). A 304 means
     "nothing changed" — skip the whole page for free. ETags/Last-Modified are
     cached per URL between runs.
  2. Record-level: diff freshly-scraped rows against the last snapshot (reusing
     the change-monitor) and return ONLY the added/changed records — so a daily
     job emits deltas, not the whole dataset.

Also supports cursor/high-watermark state (max id / max date seen) so paginated
APIs can resume from where they left off.

Deterministic. No LLM.
"""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

import orjson

from abom81.config import settings

_STATE_DIR = settings.knowledge_dir.parent / "incremental"
_STATE_DIR.mkdir(parents=True, exist_ok=True)


def _state_path(name: str) -> Path:
    return _STATE_DIR / f"{name.replace('/', '_').replace('.', '_')}.json"


def _load_state(name: str) -> dict:
    p = _state_path(name)
    if p.exists():
        try:
            state = orjson.loads(p.read_bytes())
            return state if isinstance(state, dict) else {}
        except Exception:
            return {}
    return {}


def _save_state(name: str, state: dict):
    _state_path(name).write_bytes(orjson.dumps(state))


# ---------------------------------------------------------------------------
# 1. HTTP-level conditional fetch
# ---------------------------------------------------------------------------
def conditional_fetch(url: str, name: str = "") -> dict:
    """
    GET `url` with conditional headers from the last run. If the server returns
    304 Not Modified, report unchanged (no body). Otherwise return the body and
    cache the new ETag/Last-Modified.
    """
    import httpx
    name = name or url
    state = _load_state(name)
    headers = {"User-Agent": settings.user_agent}
    # A caller can reuse a job name across URLs. Validators belong to one URL.
    identity = sha256(url.encode("utf-8")).hexdigest()
    if state.get("validator_url_hash") == identity:
        if state.get("etag"):
            headers["If-None-Match"] = state["etag"]
        if state.get("last_modified"):
            headers["If-Modified-Since"] = state["last_modified"]
    try:
        r = httpx.get(url, headers=headers, follow_redirects=True,
                      timeout=settings.recon_timeout_sec)
    except Exception as e:
        return {"changed": None, "error": str(e)}
    if r.status_code == 304:
        if "If-None-Match" not in headers and "If-Modified-Since" not in headers:
            return {"changed": None, "status": 304, "error": "Unsolicited HTTP 304"}
        return {"changed": False, "status": 304, "note": "not modified since last run"}
    if not 200 <= r.status_code < 300:
        return {"changed": None, "status": r.status_code, "error": f"HTTP {r.status_code}"}
    new = {"etag": r.headers.get("ETag", ""),
           "last_modified": r.headers.get("Last-Modified", "")}
    if new["etag"] or new["last_modified"] or state.get("etag") or state.get("last_modified"):
        state.update(new, validator_url_hash=identity)
        _save_state(name, state)
    return {"changed": True, "status": r.status_code, "content": r.text,
            "etag": new["etag"], "last_modified": new["last_modified"]}


# ---------------------------------------------------------------------------
# 2. Record-level delta (reuses the change-monitor)
# ---------------------------------------------------------------------------
def deltas(name: str, records: list[dict], key_field: str = "") -> dict:
    """
    Given freshly-scraped `records`, return ONLY the ones that are new or changed
    since the last run for `name`, and persist the new snapshot. First run returns
    everything (baseline). Uses the change-monitor's keyed diff.
    """
    from abom81 import monitor
    res = monitor.snapshot_and_diff(name, records, key=key_field or None)
    if res.get("first_run"):
        return {"first_run": True, "new_or_changed": records,
                "n": len(records), "note": "baseline — full set emitted once."}
    changed_rows = [c for c in res.get("changed", [])]
    new_rows = res.get("added", [])
    return {"first_run": False, "added": new_rows,
            "changed": changed_rows, "removed": res.get("removed", []),
            "counts": res.get("counts"),
            "new_or_changed": new_rows,   # the delta to append downstream
            "n": len(new_rows)}


# ---------------------------------------------------------------------------
# 3. High-watermark cursor (resume paginated APIs from last position)
# ---------------------------------------------------------------------------
def get_watermark(name: str, field: str = "id"):
    """Return the highest value of `field` seen last run (for `WHERE field > wm`)."""
    return _load_state(name).get(f"watermark_{field}")


def set_watermark(name: str, field: str, records: list[dict]):
    """Update the high-watermark from a batch of records."""
    vals = [r.get(field) for r in records if r.get(field) is not None]
    if not vals:
        return
    state = _load_state(name)
    key = f"watermark_{field}"
    if state.get(key) is not None:
        vals.append(state[key])

    def order(value):
        return (1, value) if isinstance(value, (int, float)) else (0, str(value))

    state[key] = max(vals, key=order)
    _save_state(name, state)


def socrata_incremental_where(name: str, date_field: str = ":updated_at") -> str:
    """
    Build a Socrata $where clause to pull only rows changed since last run,
    using the stored high-watermark on `date_field`. Empty string on first run.
    """
    wm = get_watermark(name, date_field)
    return f"{date_field} > '{wm}'" if wm is not None and wm != "" else ""
