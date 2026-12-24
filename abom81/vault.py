"""
Session-trust vault — accumulate a site's trust forever, for free.
==================================================================
Anti-bots grant trust over a session: cookies, localStorage tokens, a passed
challenge, consent acceptance. A fresh browser throws that away every run and
starts from suspicion. The vault persists a domain's FULL browser storage state
(cookies + per-origin localStorage) to disk and restores it on the next run, so
the 20th visit looks like a loyal returning user, not a first-timer.

It bridges the browser and HTTP tiers: the same stored cookies feed the clearance
handoff (`cookiejar`), so a trust token earned once in the browser also authorises
fast plain-HTTP requests until it expires.

Uses Playwright's portable `storage_state` (cookies + origins). Deterministic. No LLM.
"""

from __future__ import annotations

import time

from abom81.config import settings
from abom81.frontier import registered_domain

_DIR = settings.knowledge_dir.parent / "vault"
_TTL = 7 * 24 * 3600.0    # a week; trust cookies live longer than clearance cookies


def _path(host: str):
    dom = registered_domain(host if "://" in host else "https://" + host)
    return _DIR / f"{dom.replace('/', '_')}.json"


def save_state(host: str, storage_state: dict):
    """Persist a Playwright storage_state (cookies + per-origin localStorage)."""
    if not storage_state:
        return
    try:
        import orjson
        _DIR.mkdir(parents=True, exist_ok=True)
        payload = {"ts": time.time(), "state": storage_state}
        _path(host).write_bytes(orjson.dumps(payload))
        # also feed the cookies to the clearance handoff for the HTTP tiers
        cookies = {c["name"]: c["value"] for c in storage_state.get("cookies", [])}
        if cookies:
            from abom81 import cookiejar
            cookiejar.store(host, cookies, "", clearance_only=False)
    except Exception:
        pass


def load_state(host: str) -> dict | None:
    """The stored storage_state for this domain, or None if absent/expired."""
    p = _path(host)
    if not p.exists():
        return None
    try:
        import orjson
        payload = orjson.loads(p.read_bytes())
        if time.time() - payload.get("ts", 0) > _TTL:
            p.unlink(missing_ok=True)
            return None
        return payload.get("state")
    except Exception:
        return None


def has(host: str) -> bool:
    return load_state(host) is not None


def clear(host: str = ""):
    if host:
        _path(host).unlink(missing_ok=True)
    elif _DIR.exists():
        for f in _DIR.glob("*.json"):
            f.unlink(missing_ok=True)


def stats() -> dict:
    if not _DIR.exists():
        return {"domains": 0, "list": []}
    now = time.time()
    live = []
    for f in _DIR.glob("*.json"):
        try:
            import orjson
            if now - orjson.loads(f.read_bytes()).get("ts", 0) <= _TTL:
                live.append(f.stem)
        except Exception:
            pass
    return {"domains": len(live), "list": live[:20], "ttl_days": round(_TTL / 86400)}
