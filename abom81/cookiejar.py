"""
Clearance-cookie handoff — solve once in a browser, then scrape at HTTP speed.
=============================================================================
When the Camoufox tier clears a Cloudflare/DataDome/Incapsula challenge it earns a
clearance cookie (cf_clearance, datadome, __cf_bm, incap_ses/visid_incap) bound to
that session's User-Agent. The expensive part is the browser + the challenge; the
cookie itself then authorises fast plain-HTTP requests.

This is a tiny per-domain store of {cookies, user_agent, ts}. The browser tier
writes to it on success; the httpx/curl_cffi engines read it and replay the cookie
(with the SAME UA the browser used, so the fingerprint stays coherent). A short TTL
keeps stale clearances from being reused. Net effect: pay the browser cost once per
domain, then pull thousands of pages fast. Zero deps.
"""

from __future__ import annotations

import time

# Cookie names worth carrying over (the ones anti-bots issue after a challenge).
CLEARANCE_NAMES = ("cf_clearance", "__cf_bm", "datadome", "incap_ses", "visid_incap",
                   "_incap_", "reese84", "ak_bmsc", "bm_sv", "bm_sz", "_abck",
                   "px", "_px", "pxvid", "JSESSIONID", "TS")

_STORE: dict[str, dict] = {}
_TTL = 900.0  # seconds; clearance cookies rotate — don't trust them for long


def _reg_domain(host: str) -> str:
    try:
        from abom81.frontier import registered_domain
        return registered_domain(host)
    except Exception:
        return host.lower()


def _is_clearance(name: str) -> bool:
    n = name.lower()
    return any(n == c or n.startswith(c) for c in (c.lower() for c in CLEARANCE_NAMES))


def store(host: str, cookies: dict, user_agent: str = "", clearance_only: bool = True):
    """Record the cookies (and UA) a browser session obtained for this domain."""
    if not cookies:
        return
    keep = {k: v for k, v in cookies.items() if (not clearance_only or _is_clearance(k))}
    if not keep:
        # No named clearance cookie — keep the whole jar; some WAFs use custom names.
        keep = dict(cookies)
    _STORE[_reg_domain(host)] = {"cookies": keep, "ua": user_agent, "ts": time.time()}


def get(host: str) -> dict | None:
    """Fresh clearance state for this domain, or None if absent/expired."""
    rec = _STORE.get(_reg_domain(host))
    if not rec:
        return None
    if time.time() - rec["ts"] > _TTL:
        _STORE.pop(_reg_domain(host), None)
        return None
    return rec


def has(host: str) -> bool:
    return get(host) is not None


def clear(host: str = ""):
    if host:
        _STORE.pop(_reg_domain(host), None)
    else:
        _STORE.clear()


def stats() -> dict:
    now = time.time()
    live = [d for d, r in _STORE.items() if now - r["ts"] <= _TTL]
    return {"domains_with_clearance": len(live), "domains": live[:20], "ttl_sec": _TTL}
