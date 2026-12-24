"""
Smart fetch — one call that auto-escalates through the stealth ladder.
=====================================================================
Instead of manually picking a fetcher and reacting to blocks, `smart_fetch(url)`
proactively escalates on failure and applies stealth as needed:

  httpx  →  curl_cffi (TLS impersonation)  →  Scrapling/Camoufox (stealth browser)

It detects the block type (403 / Cloudflare / Incapsula / rate-limit) and jumps
straight to the right tier, remembers what worked per-domain (so the next fetch
starts there), and applies human pacing when a site rate-limits. This is the
"auto-apply stealth" layer — the reactive escalation the arsenal describes, made
automatic and reusable by every other module.

Graceful: every engine is optional; missing ones are skipped.
"""

from __future__ import annotations

import time
from urllib.parse import urlparse

from abom81.config import settings
from abom81.engines import TIERS as _TIERS, ENGINES as _ENGINES

# Per-domain memory of the tier that last worked (avoids re-escalating every time).
# Persisted to disk so a restart doesn't re-pay the escalation cost per domain.
_DOMAIN_TIER: dict[str, int] = {}
_RECIPE_FILE = settings.knowledge_dir.parent / "fetch_recipes.json"
# Per-domain: did we already try the free Incapsula ___utmvc mint this session?
_minted: dict[str, bool] = {}


def _load_recipes():
    global _DOMAIN_TIER
    try:
        import orjson
        if _RECIPE_FILE.exists():
            _DOMAIN_TIER = {k: int(v) for k, v in orjson.loads(_RECIPE_FILE.read_bytes()).items()}
    except Exception:
        _DOMAIN_TIER = {}


def _save_recipe(domain: str, tier: int):
    _DOMAIN_TIER[domain] = tier
    try:
        import orjson
        _RECIPE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _RECIPE_FILE.write_bytes(orjson.dumps(_DOMAIN_TIER))
    except Exception:
        pass


_load_recipes()


def _proxy_none() -> bool:
    """True when no proxy is configured (racing is only worth it on the direct path)."""
    try:
        from abom81 import proxies
        return not proxies.configured()
    except Exception:
        return True


def _race_cold(url, headers, meter=None):
    """
    Cold-start latency win: race the two cheap HTTP tiers (httpx, curl_cffi)
    concurrently and take the first that returns un-blocked. Only used when we have
    no per-domain recipe yet. Returns a FetchResult or None (fall to the ladder).

    `meter` is passed in explicitly (not read from the contextvar) because these
    requests run in a ThreadPoolExecutor that doesn't inherit the ambient context —
    so cost would otherwise be lost for every cold-race win. The meter is
    thread-safe, so each raced request is counted where it actually happens.
    """
    import concurrent.futures as cf
    def attempt(name):
        t0 = time.time()
        try:
            status, html = _ENGINES[name](url, headers)
        except Exception as e:
            if meter:
                meter.add_http(1)
            return FetchResult(url, None, "", name, blocked=True,
                               protection=f"error:{type(e).__name__}", elapsed=time.time() - t0)
        if meter:
            meter.add_http(1)
        blocked, protection = _detect_block(status, html)
        return FetchResult(url, status, html, name, blocked, protection, time.time() - t0)
    with cf.ThreadPoolExecutor(max_workers=2) as ex:
        futs = {ex.submit(attempt, n): n for n in ("httpx", "curl_cffi")}
        results = []
        for fut in cf.as_completed(futs):
            r = fut.result()
            if r.ok():
                return r
            results.append(r)
    return None

_BLOCK_MARKERS = {
    "cloudflare": ["/cdn-cgi/", "cf-ray", "checking your browser", "cf_chl", "turnstile"],
    "incapsula": ["incapsula", "_incap_", "visid_incap", "/_incapsula_", "imperva"],
    "datadome": ["datadome", "captcha-delivery", "geo.captcha-delivery"],
    "perimeterx": ["px-captcha", "_pxhd", "perimeterx", "human-challenge", "px.gw"],
    "akamai": ["ak_bmsc", "_abck", "reference #", "bm-verify"],
    "kasada": ["kpsdk", "kasada", "/149e9513-01fa-4fb0-aad4-566afd725d1b/"],
}


class FetchResult:
    __slots__ = ("url", "status", "html", "engine", "blocked", "protection", "elapsed", "hint")

    def __init__(self, url, status, html, engine, blocked=False, protection="", elapsed=0.0, hint=None):
        self.url = url
        self.status = status
        self.html = html or ""
        self.engine = engine
        self.blocked = blocked
        self.protection = protection
        self.elapsed = elapsed
        self.hint = hint

    def ok(self) -> bool:
        return not self.blocked and self.status and self.status < 400 and len(self.html) > 200

    def as_dict(self) -> dict:
        d = {"url": self.url, "status": self.status, "engine": self.engine,
             "blocked": self.blocked, "protection": self.protection,
             "html_len": len(self.html), "elapsed_sec": round(self.elapsed, 2)}
        if self.hint:
            d["hint"] = self.hint
        return d


def _blocked_guidance(protection: str) -> dict:
    """What actually moves the needle for a protection we couldn't clear."""
    from abom81 import proxies, solvers, stealth
    challenge = _SOLVER_FOR.get(protection)
    return {
        "protection": protection,
        "proxy_configured": proxies.configured(),
        "camoufox_available": stealth.available(),
        "solver_for": challenge,
        "solver_configured": bool(challenge) and any(solvers.available().values()),
        "next": ("Set a residential/mobile proxy ([proxies]) — IP reputation is the "
                 "top lever." if not proxies.configured() else
                 (f"A {challenge} solver would target this; configure [solvers]."
                  if challenge and not any(solvers.available().values())
                  else "Proxy + browser + solver all in play; target may need a warmed "
                       "session or is genuinely hard.")),
    }


def _detect_block(status: int, html: str) -> tuple[bool, str]:
    low = (html or "").lower()
    if status in (403, 429, 503):
        for name, marks in _BLOCK_MARKERS.items():
            if any(m in low for m in marks):
                return True, name
        return True, "unknown"
    # 200 but a challenge page
    for name, marks in _BLOCK_MARKERS.items():
        if any(m in low for m in marks) and len(html) < 5000:
            return True, name
    if len(html) < 250 and status == 200:
        return True, "js_shell"  # SPA shell — needs a browser
    return False, ""


# Detected protection → the challenge type a paid solver would target (solvers.py).
_SOLVER_FOR = {"datadome": "datadome", "akamai": "akamai", "perimeterx": "datadome",
               "cloudflare": "turnstile"}


# Ladder indices: 0 httpx · 1 curl_cffi · 2 rnet · 3 scrapling · 4 camoufox
def _min_tier_for(protection: str) -> int:
    """
    Vendor playbook — jump to the CHEAPEST tier that can defeat a detected
    protection, so we lean on free paths before browsers/solvers:
      • akamai      → rnet (Rust HTTP/2 + Akamai frame order; no browser)
      • cloudflare  → curl_cffi TLS impersonation (Turnstile handled at the browser)
      • incapsula   → the free utmvc minter runs first (see _try_incapsula_mint);
                      otherwise Chromium stealth
      • datadome / perimeterx / kasada → Camoufox (real browser executes the JS)
    """
    if protection == "akamai":
        return 2  # rnet
    if protection in ("datadome", "perimeterx", "kasada"):
        return 4  # Camoufox
    if protection in ("incapsula", "js_shell"):
        return 3  # Chromium stealth (after the free minter is tried)
    if protection in ("cloudflare", "unknown"):
        return 1  # TLS impersonation first
    return 0


def _try_incapsula_mint(url: str, block_html: str, user_agent: str) -> bool:
    """
    Free Incapsula/Imperva path: pull the ___utmvc challenge script out of the block
    page, run it in QuickJS to recover the clearance cookie (no browser), and stash
    it so the HTTP tier replays it. Returns True if a cookie was minted.
    """
    import re
    from urllib.parse import urljoin
    try:
        m = re.search(r'src\s*=\s*["\']([^"\']*_Incapsula_Resource[^"\']*)', block_html, re.I)
        if not m:
            return False
        import httpx
        from abom81 import minter, cookiejar
        script_url = urljoin(url, m.group(1))
        script = httpx.get(script_url, timeout=15,
                           headers={"User-Agent": user_agent or settings.user_agent}).text
        res = minter.solve_incapsula_utmvc(script, user_agent or settings.user_agent, href=url)
        if res.get("ok") and res.get("cookie"):
            cookiejar.store(url, {"___utmvc": res["cookie"]}, user_agent)
            return True
    except Exception:
        pass
    return False


def smart_fetch(url: str, max_tier: int = 3, pacing: str = "",
                sustain: bool = True) -> FetchResult:
    """
    Fetch `url`, auto-escalating through the stealth ladder until it succeeds.
    Starts at the per-domain remembered tier (or the tier the detected protection
    needs) and climbs on block.

    When `sustain` (default), applies the politeness governor (rate-limit +
    robots.txt + adaptive backoff) and rotates a fresh identity (proxy +
    fingerprint) whenever an identity gets blocked — so long/recurring harvests
    don't get the IP banned.
    """
    domain = urlparse(url if "://" in url else "https://" + url).netloc.lower()
    gov = pool = ident = None
    if sustain:
        from abom81 import sustain as sus
        gov, pool = sus.governor(), sus.identity_pool()
        if not gov.allowed(url):
            return FetchResult(url, None, "", "robots", blocked=True, protection="robots_disallow")
        ident = pool.get()
    headers = (ident.headers if ident else {
        "User-Agent": settings.user_agent,
        "Accept": "text/html,application/xhtml+xml,*/*",
        "Accept-Language": "en-US,en;q=0.9"})
    from abom81 import cost
    meter = cost.current()
    start_tier = _DOMAIN_TIER.get(domain, 0)
    # Cold start (no recipe for this domain): race the two cheap HTTP tiers.
    if start_tier == 0 and sustain and _proxy_none():
        raced = _race_cold(url, headers, meter)
        if raced is not None and raced.ok():
            _save_recipe(domain, _TIERS.index(raced.engine) if raced.engine in _TIERS else 0)
            if gov:
                gov.record(url, ok=True)
            return raced
    last = None
    tier = start_tier
    while tier <= min(max_tier, len(_TIERS) - 1):
        engine = _TIERS[tier]
        fn = _ENGINES.get(engine)
        if not fn:
            tier += 1
            continue
        # Browser tiers are the expensive ones — check the budget BEFORE spending.
        is_browser = engine in ("scrapling", "camoufox")
        if is_browser:
            try:
                meter.guard()
            except cost.BudgetExceeded as be:
                return FetchResult(url, None, "", engine, blocked=True,
                                   protection="budget", hint=be.as_error()["error"])
        if gov:
            gov.wait(url)
        t0 = time.time()
        try:
            status, html = fn(url, headers)
        except Exception as e:
            last = FetchResult(url, None, "", engine, blocked=True,
                               protection=f"error:{type(e).__name__}", elapsed=time.time() - t0)
            meter.add_http(1)
            if gov:
                gov.record(url, ok=False)
            tier += 1
            continue
        meter.add_http(1)
        if is_browser:
            try:
                meter.add_browser_sec(time.time() - t0)
            except cost.BudgetExceeded as be:
                return FetchResult(url, status, html, engine, blocked=True,
                                   protection="budget", hint=be.as_error()["error"])
        blocked, protection = _detect_block(status, html)
        res = FetchResult(url, status, html, engine, blocked, protection, time.time() - t0)
        if gov:
            gov.record(url, ok=res.ok(), throttled=(status in (429, 503)))
            gov.note_latency(url, res.elapsed)   # pre-emptive backoff on latency creep
        if res.ok():
            # Session economy: if a BROWSER tier won and it banked a clearance
            # cookie, the next page can replay that cookie over cheap TLS-HTTP —
            # so remember the cheap tier, not the browser, and only re-escalate if
            # the cookie later fails. This is the browser-earns-once, HTTP-harvests-
            # cheap default path.
            try:
                from abom81 import cookiejar, session as _sess
                if is_browser and cookiejar.has(domain):
                    _save_recipe(domain, 1)   # curl_cffi: TLS impersonation + cookie
                    _sess.record_success(url, engine=engine, tier=1, ua=headers.get("User-Agent", ""))
                else:
                    _save_recipe(domain, tier)
                    _sess.record_success(url, engine=engine, tier=tier, ua=headers.get("User-Agent", ""))
            except Exception:
                _save_recipe(domain, tier)
            return res
        last = res
        # Free Incapsula path: mint the ___utmvc cookie locally and RETRY the same
        # (cheap HTTP) tier before spending a browser. Only attempt once.
        if protection == "incapsula" and not _minted.get(domain) and \
                _try_incapsula_mint(url, res.html, headers.get("User-Agent", "")):
            _minted[domain] = True
            continue  # re-run this tier; the engine now replays the minted cookie
        # a blocked identity is burned; next attempt gets a fresh one
        if pool and ident and protection not in ("js_shell",):
            pool.retire(ident)
            ident = pool.get()
            headers = ident.headers
        tier = max(tier + 1, _min_tier_for(protection))
        if pacing == "human" and protection in ("unknown", "akamai"):
            time.sleep(1.5)
    if last is not None:
        try:
            last.hint = _blocked_guidance(last.protection)
        except Exception:
            pass
        return last
    return FetchResult(url, None, "", "none", blocked=True, protection="exhausted")


def fetch_status(url: str) -> dict:
    """Quick probe: what tier/engine is needed for this URL (for planning)."""
    r = smart_fetch(url)
    return {**r.as_dict(), "ok": r.ok(),
            "recommended_engine": r.engine if r.ok() else "manual review"}


async def afetch(url: str, max_tier: int = 3, pacing: str = "", sustain: bool = True):
    """
    Async wrapper over smart_fetch — runs the (thread-safe) sync ladder in a worker
    thread so many URLs can be fetched concurrently (crawler / distributed workers)
    without rewriting the engines. Returns a FetchResult.
    """
    import asyncio
    return await asyncio.to_thread(smart_fetch, url, max_tier, pacing, sustain)
