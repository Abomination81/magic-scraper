"""
Session OS — one trust primitive the whole toolbox shares.
==========================================================
Trust is earned once and should be spent many times. Three stores already hold
pieces of a site's trust:

  • vault.py      — full browser storage_state (cookies + localStorage), 7-day TTL
  • cookiejar.py  — the clearance cookies the HTTP tiers replay, short TTL
  • fetch recipes — the cheapest engine tier that last worked, per domain

This module composes them into ONE object keyed by registered domain, plus a small
meta record (preferred engine, last success, row count, UA). The economy it enables:
a browser clears a challenge *once*, the clearance cookie is banked, and every later
page for that domain is pulled over cheap HTTP — the browser is only re-summoned when
the trust dies. `get`/`save`/`status`/`clear`/`refresh` are the ops the `session`
supertool exposes. Deterministic. No LLM.
"""

from __future__ import annotations

import time

from abom81.config import settings
from abom81.frontier import registered_domain

_META_FILE = settings.knowledge_dir.parent / "sessions_meta.json"
_META: dict[str, dict] = {}
_META_TTL = 7 * 24 * 3600.0


def _reg(domain: str) -> str:
    d = domain if "://" in domain else "https://" + domain
    try:
        return registered_domain(d)
    except Exception:
        return domain.lower()


def _load_meta():
    global _META
    try:
        import orjson
        if _META_FILE.exists():
            _META = orjson.loads(_META_FILE.read_bytes())
    except Exception:
        _META = {}


def _save_meta():
    try:
        import orjson
        _META_FILE.parent.mkdir(parents=True, exist_ok=True)
        _META_FILE.write_bytes(orjson.dumps(_META))
    except Exception:
        pass


_load_meta()


# ---------------------------------------------------------------------------
# Compose the three stores into one view
# ---------------------------------------------------------------------------
def get(domain: str) -> dict:
    """The full trust state for a domain: storage, clearance, recipe tier, meta."""
    from abom81 import vault, cookiejar, fetch, engines
    reg = _reg(domain)
    state = vault.load_state(domain)
    clr = cookiejar.get(domain)
    tier = fetch._DOMAIN_TIER.get(_host(domain))
    if tier is None:
        tier = fetch._DOMAIN_TIER.get(reg)
    meta = _META.get(reg, {})
    now = time.time()
    return {
        "domain": reg,
        "has_state": bool(state),
        "has_clearance": bool(clr),
        "clearance_cookies": list((clr or {}).get("cookies", {}).keys())[:12],
        "clearance_ua": (clr or {}).get("ua", "") or meta.get("ua", ""),
        "clearance_age_sec": round(now - clr["ts"], 1) if clr else None,
        "preferred_tier": tier,
        "preferred_engine": engines.TIERS[tier] if isinstance(tier, int)
        and 0 <= tier < len(engines.TIERS) else None,
        "last_ok_age_sec": round(now - meta["last_ok_ts"], 1) if meta.get("last_ok_ts") else None,
        "last_engine": meta.get("engine"),
        "last_rows": meta.get("n"),
        "trusted": bool(state) or bool(clr),
    }


def _host(domain: str) -> str:
    from urllib.parse import urlparse
    d = domain if "://" in domain else "https://" + domain
    return urlparse(d).netloc.lower()


def record_success(url: str, engine: str = "", tier: int = None, n: int = 0, ua: str = ""):
    """Note a successful pull so future planning prefers what worked here."""
    reg = _reg(url)
    m = _META.setdefault(reg, {})
    m["last_ok_ts"] = time.time()
    if engine:
        m["engine"] = engine
    if tier is not None:
        m["tier"] = int(tier)
    if n:
        m["n"] = int(n)
    if ua:
        m["ua"] = ua
    _save_meta()


def save(domain: str, storage_state: dict = None, cookies: dict = None,
         ua: str = "", tier: int = None, engine: str = "", n: int = 0) -> dict:
    """Persist trust for a domain across all three stores + meta."""
    from abom81 import vault, cookiejar, fetch
    if storage_state:
        vault.save_state(domain, storage_state)
    if cookies:
        cookiejar.store(domain, cookies, ua, clearance_only=False)
    if tier is not None:
        fetch._save_recipe(_host(domain), int(tier))
    record_success(domain, engine=engine, tier=tier, n=n, ua=ua)
    return get(domain)


def clear(domain: str = "") -> dict:
    """Forget trust — one domain, or everything."""
    from abom81 import vault, cookiejar, fetch
    vault.clear(domain)
    cookiejar.clear(domain)
    if domain:
        reg = _reg(domain)
        _META.pop(reg, None)
        fetch._DOMAIN_TIER.pop(_host(domain), None)
        fetch._DOMAIN_TIER.pop(reg, None)
    else:
        _META.clear()
        fetch._DOMAIN_TIER.clear()
    _save_meta()
    try:                                    # persist the pruned recipe map
        import orjson
        fetch._RECIPE_FILE.parent.mkdir(parents=True, exist_ok=True)
        fetch._RECIPE_FILE.write_bytes(orjson.dumps(fetch._DOMAIN_TIER))
    except Exception:
        pass
    return {"ok": True, "cleared": domain or "all"}


def status(domain: str = "") -> dict:
    """One domain's trust, or a fleet-wide summary across all stores."""
    if domain:
        return {"ok": True, **get(domain)}
    from abom81 import vault, cookiejar, fetch
    now = time.time()
    live_meta = {d: m for d, m in _META.items()
                 if now - m.get("last_ok_ts", 0) <= _META_TTL}
    return {
        "ok": True,
        "vault": vault.stats(),
        "clearance": cookiejar.stats(),
        "recipes": {"domains": len(fetch._DOMAIN_TIER)},
        "sessions": {"tracked": len(live_meta),
                     "domains": list(live_meta.keys())[:20]},
    }


async def refresh(url: str, warm: bool = True) -> dict:
    """Re-mint a domain's session in a real browser (clears a live challenge, banks
    the storage_state + clearance cookie). Degrades cleanly without the browsers
    extra. Returns the refreshed session view."""
    from abom81 import stealth, errors
    if not stealth.available():
        return errors.error("dependency", "camoufox not installed (browsers extra)",
                            hint="pip install -e '.[browsers]' to enable session refresh.")
    target = url if "://" in url else "https://" + url
    try:
        async with stealth.StealthSession(headless=True) as s:
            res = await s.fetch(target, warm=warm, use_vault=True)
    except Exception as e:
        return errors.from_exception(e, url=target)
    if not res.get("ok"):
        return res
    record_success(target, engine="camoufox", n=0, ua=res.get("user_agent", ""))
    return {"ok": True, "refreshed": True, "cleared_challenge": res.get("cleared"),
            **get(target)}
