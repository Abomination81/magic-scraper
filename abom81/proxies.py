"""
Proxy provider layer — the single biggest anti-bot lever.
=========================================================
Datacenter IPs are burned against DataDome / Akamai / Kasada / Cloudflare
Enterprise. Residential and (better) mobile IPs are what actually pass. This
module turns a configured account into rotating, geo-targetable, sticky-session
proxy URLs the fetch ladder and stealth browser can use.

Providers are config-keyed and OFF by default — with nothing configured,
`get_proxy()` returns None (direct, your own IP), so nothing silently routes your
traffic. Configure in `config.toml [proxies]` or via env:

    [proxies]
    provider = "brightdata"        # brightdata | oxylabs | iproyal | smartproxy | env | none
    kind     = "residential"       # residential | mobile | datacenter
    username = "..."               # or ABOM81_PROXY_USERNAME
    password = "..."               # or ABOM81_PROXY_PASSWORD
    country  = "us"                # optional geo
    sticky   = true                # keep one IP per session id

`env` provider reads a comma-separated ABOM81_PROXIES list. A pool tracks health
so repeatedly-blocked endpoints are retired.

Deterministic. No LLM.
"""

from __future__ import annotations

import os

from abom81.config import settings

# Gateway host:port templates per provider. `{kind}` picks the network; the
# session/country params ride in the USERNAME per each provider's convention.
_GATEWAYS = {
    "brightdata": {"host": "brd.superproxy.io", "port": 22225},
    "oxylabs":    {"residential": ("pr.oxylabs.io", 7777),
                   "mobile": ("mobile.oxylabs.io", 8080),
                   "datacenter": ("dc.oxylabs.io", 8000)},
    "iproyal":    {"host": "geo.iproyal.com", "port": 12321},
    "smartproxy": {"residential": ("gate.smartproxy.com", 7000),
                   "mobile": ("gate.smartproxy.com", 7000),
                   "datacenter": ("gate.smartproxy.com", 7000)},
}


def _cfg(key: str, env: str, default: str = "") -> str:
    return os.getenv(env) or str(settings.proxies.get(key, default) or "")


def configured() -> bool:
    """True if a proxy provider is set up (else get_proxy returns None = direct)."""
    prov = _cfg("provider", "ABOM81_PROXY_PROVIDER", "none").lower()
    if prov in ("", "none"):
        return False
    if prov == "env":
        return bool(os.getenv("ABOM81_PROXIES"))
    if prov == "twocaptcha":
        from abom81 import twocaptcha
        return twocaptcha.proxy_url() is not None
    return bool(_cfg("username", "ABOM81_PROXY_USERNAME"))


def build_proxy_url(session: str = "", country: str = "", kind: str = "") -> str | None:
    """
    Build one authenticated proxy URL for the configured provider, encoding the
    network (residential/mobile), optional country, and a sticky session id in the
    username the way each provider expects. Returns None when unconfigured.
    """
    prov = _cfg("provider", "ABOM81_PROXY_PROVIDER", "none").lower()
    if prov in ("", "none"):
        return None

    if prov == "env":
        pool = [p.strip() for p in os.getenv("ABOM81_PROXIES", "").split(",") if p.strip()]
        return pool[0] if pool else None

    if prov == "twocaptcha":
        from abom81 import twocaptcha
        return twocaptcha.proxy_url(session=session, country=country)

    user = _cfg("username", "ABOM81_PROXY_USERNAME")
    pw = _cfg("password", "ABOM81_PROXY_PASSWORD")
    kind = (kind or _cfg("kind", "ABOM81_PROXY_KIND", "residential")).lower()
    country = country or _cfg("country", "ABOM81_PROXY_COUNTRY")
    sticky = str(settings.proxies.get("sticky", True)).lower() != "false"
    if not user:
        return None

    if prov == "brightdata":
        # bright data: user-<zone>-country-<cc>-session-<id> : pass @host:port
        parts = [user]
        if country:
            parts.append(f"country-{country}")
        if sticky and session:
            parts.append(f"session-{session}")
        g = _GATEWAYS["brightdata"]
        return f"http://{'-'.join(parts)}:{pw}@{g['host']}:{g['port']}"

    if prov == "oxylabs":
        host, port = _GATEWAYS["oxylabs"].get(kind, _GATEWAYS["oxylabs"]["residential"])
        parts = [f"customer-{user}"]
        if country:
            parts.append(f"cc-{country}")
        if sticky and session:
            parts.append(f"sessid-{session}")
        return f"http://{'-'.join(parts)}:{pw}@{host}:{port}"

    if prov == "smartproxy":
        host, port = _GATEWAYS["smartproxy"].get(kind, _GATEWAYS["smartproxy"]["residential"])
        parts = [f"user-{user}"]
        if country:
            parts.append(f"country-{country}")
        if sticky and session:
            parts.append(f"session-{session}")
        return f"http://{'-'.join(parts)}:{pw}@{host}:{port}"

    if prov == "iproyal":
        g = _GATEWAYS["iproyal"]
        extra = []
        if country:
            extra.append(f"country-{country}")
        if sticky and session:
            extra.append(f"session-{session}")
        tail = ("_" + "_".join(extra)) if extra else ""
        return f"http://{user}:{pw}{tail}@{g['host']}:{g['port']}"

    return None


class ProxyPool:
    """
    Issues proxy URLs (one per sticky session id), tracks per-session health, and
    retires endpoints that keep getting blocked so the next request rotates away.
    """

    def __init__(self):
        self._live: dict[str, str] = {}      # session id → url
        self._score: dict[str, int] = {}     # session id → health (starts 3)
        self._n = 0

    def get(self, session: str = "", country: str = "", kind: str = "") -> str | None:
        if not configured():
            return None
        sid = session or f"s{self._n}"
        if sid not in self._live or self._score.get(sid, 0) <= 0:
            self._n += 1
            sid = session or f"s{self._n}"
            url = build_proxy_url(session=sid, country=country, kind=kind)
            if not url:
                return None
            self._live[sid] = url
            self._score[sid] = 3
        return self._live[sid]

    def record(self, session: str, ok: bool):
        sid = session or (next(iter(self._live), ""))
        if not sid:
            return
        self._score[sid] = min(3, self._score.get(sid, 3) + 1) if ok \
            else self._score.get(sid, 3) - 1

    def stats(self) -> dict:
        return {"configured": configured(),
                "provider": _cfg("provider", "ABOM81_PROXY_PROVIDER", "none"),
                "live_sessions": len(self._live),
                "healthy": sum(1 for v in self._score.values() if v > 0)}


_POOL = ProxyPool()


def pool() -> ProxyPool:
    return _POOL


def get_proxy(session: str = "", country: str = "", kind: str = "") -> str | None:
    """One proxy URL for the configured provider, or None (direct) if unconfigured."""
    return _POOL.get(session=session, country=country, kind=kind)


def stats() -> dict:
    return _POOL.stats()
