"""
Fetch engines — the stealth ladder that actually runs.
======================================================
The IMPLEMENTED HTTP/browser engines, lowest-suspicion (fastest) to highest:

    httpx  →  curl_cffi (TLS/JA3 impersonation)  →  scrapling (stealth browser)

Each engine is a plain callable `(url, headers) -> (status, html)` that raises on
failure. `ENGINES` maps a tier name to its callable; `TIERS` is the escalation
order. `fetch.smart_fetch` orchestrates over these (block detection, escalation,
per-domain memory, sustain).

This is the *implementation* half of the fetch story. The *recommendation* half —
which engines exist and when to prefer each — lives in `arsenal.py` (knowledge,
runs nothing). Keeping them apart is deliberate.

Every engine is optional; a missing dependency simply raises and the orchestrator
escalates past it.
"""

from __future__ import annotations

from abom81.config import settings
from abom81.util import resolve_proxy

# Escalation ladder (index → engine name). Higher = stealthier / slower.
# httpx → curl_cffi (TLS/JA3) → rnet (TLS + HTTP/2 Akamai order, Rust) →
# scrapling (Chromium stealth) → camoufox (Firefox, C++ fingerprint; top rung).
TIERS = ("httpx", "curl_cffi", "rnet", "scrapling", "camoufox")


def _proxy() -> str | None:
    """A proxy from the residential/mobile pool if configured, else the single
    env/config proxy, else None (direct)."""
    try:
        from abom81.proxies import get_proxy, configured
        if configured():
            return get_proxy()
    except Exception:
        pass
    return resolve_proxy()


def _profile_and_headers(url, headers):
    """
    Coherent identity for an HTTP request: if a browser earned a clearance cookie
    for this domain, replay it with the SAME UA/browser family (fingerprint stays
    consistent). Otherwise pick a coherent browser profile. Returns
    (profile, headers, cookies).
    """
    from abom81 import profiles, cookiejar
    rec = cookiejar.get(url)
    if rec and rec.get("ua"):
        prof = profiles.match_ua(rec["ua"])
        h = prof.headers(extra={"User-Agent": rec["ua"]})  # exact UA the cookie was issued to
        return prof, h, rec.get("cookies") or {}
    prof = profiles.pick(seed=url)
    # keep any caller-supplied headers, but let the profile own UA/Accept/CH
    base = prof.headers()
    if headers:
        for k, v in headers.items():
            if k.lower() not in ("user-agent", "accept", "accept-language",
                                 "accept-encoding", "sec-ch-ua", "sec-ch-ua-platform",
                                 "sec-ch-ua-mobile"):
                base[k] = v
    return prof, base, {}


def _fetch_httpx(url, headers):
    import httpx
    prof, h, cookies = _profile_and_headers(url, headers)
    kw = {}
    try:
        from abom81 import netrotate
        src = netrotate.source_address()
        if src:
            kw["local_address"] = src   # bind a rotating IPv6 /64 source when available
    except Exception:
        pass
    transport = httpx.HTTPTransport(local_address=kw["local_address"]) if kw.get("local_address") else None
    with httpx.Client(follow_redirects=True, timeout=settings.recon_timeout_sec,
                      headers=h, http2=True, proxy=_proxy(), cookies=cookies or None,
                      transport=transport) as c:
        r = c.get(url)
        return r.status_code, r.text


def _fetch_curl_cffi(url, headers):
    from curl_cffi import requests as cffi
    prof, h, cookies = _profile_and_headers(url, headers)
    px = _proxy()
    kw = {}
    try:
        from abom81 import netrotate
        iface = netrotate.source_address()
        if iface:
            kw["interface"] = iface       # curl binds source via interface/IP
    except Exception:
        pass
    r = cffi.get(url, headers=h, impersonate=prof.curl_impersonate,
                 timeout=settings.recon_timeout_sec, cookies=cookies or None,
                 proxies={"http": px, "https": px} if px else None, **kw)
    return r.status_code, r.text


def _fetch_rnet(url, headers):
    """Rust TLS + HTTP/2 (Akamai frame/pseudo-header order) impersonation. Coherent
    profile; replays a clearance cookie via the Cookie header when we have one."""
    import rnet
    prof, h, cookies = _profile_and_headers(url, headers)
    imp = getattr(rnet.Impersonate, prof.rnet_impersonate, None)
    if imp is None:  # rnet may not carry that exact version — use the newest Chrome it has
        names = [n for n in dir(rnet.Impersonate) if n.startswith("Chrome")]
        newest = max(names, key=lambda s: int("".join(filter(str.isdigit, s)) or 0))
        imp = getattr(rnet.Impersonate, newest)
    hdr = {}
    if cookies:
        hdr["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
    client = rnet.BlockingClient(impersonate=imp)
    r = client.get(url, headers=hdr or None)
    body = r.text() if callable(getattr(r, "text", None)) else r.text
    return _status_int(getattr(r, "status_code", None) or getattr(r, "status", 200)), body


def _status_int(s) -> int:
    """rnet returns a StatusCode object, not an int — normalize either form."""
    for attr in ("as_int",):
        fn = getattr(s, attr, None)
        if callable(fn):
            try:
                return int(fn())
            except Exception:
                pass
    try:
        return int(s)
    except Exception:
        import re
        m = re.search(r"\d+", str(s))
        return int(m.group()) if m else 0


def _fetch_camoufox(url, headers):
    from abom81.stealth import fetch_camoufox
    return fetch_camoufox(url, headers)


def _fetch_scrapling(url, headers):
    from scrapling.fetchers import StealthyFetcher
    best = (None, "")
    # Incapsula/Cloudflare JS challenges resolve after the browser executes them
    # and reloads; a small wait + a couple of attempts reliably clears them.
    status, html = 200, ""
    for _ in range(3):
        try:
            page = StealthyFetcher.fetch(url, headless=True, network_idle=True,
                                         solve_cloudflare=True, wait=3000)
        except TypeError:
            page = StealthyFetcher.fetch(url, headless=True, network_idle=True)
        html = getattr(page, "html_content", None) or getattr(page, "body", "") or str(page)
        status = getattr(page, "status", 200)
        low = (html or "").lower()
        challenged = len(html) < 5000 and any(m in low for m in
                     ("incapsula", "_incap_", "/cdn-cgi/", "cf_chl", "captcha-delivery"))
        if not challenged and len(html) > len(best[1]):
            best = (status, html)
        if not challenged and len(html) > 2000:
            return status, html
    return best if best[0] is not None else (status, html)


# Tier name → implemented engine callable.
ENGINES = {"httpx": _fetch_httpx, "curl_cffi": _fetch_curl_cffi, "rnet": _fetch_rnet,
           "scrapling": _fetch_scrapling, "camoufox": _fetch_camoufox}
