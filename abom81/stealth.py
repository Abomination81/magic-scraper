"""
Stealth session engine — a real browser with a coherent fingerprint.
====================================================================
The top rung of the fetch ladder. Camoufox (a hardened Firefox) executes the
page's JS, including anti-bot challenges, with a fingerprint that is coherent at
the C++ level — the thing header-spoofing HTTP clients can't do. On top of that
this module adds the operational parts that actually get you past behavioural
systems:

  • proxy per session (residential/mobile from proxies.py) — the biggest lever;
  • session warming — land on the origin root, pause, scroll, then hit the target,
    so cookies/trust-tokens age like a real visit;
  • humanised motion — Camoufox's built-in cursor plus optional scroll jitter;
  • a leak self-check — confirm navigator.webdriver is false and no automation
    tells are present, and lint the observed fingerprint for coherence.

Honest scope: this is as far as an OSS real-browser session gets you. Against
Kasada / DataDome / Akamai at scale you still need a clean residential/mobile IP
(proxies.py) and sometimes a paid token solver (solvers.py) — both wired as
fallbacks, off until configured. Nothing here pretends to defeat what it can't.

Requires the `browsers` extra (camoufox). Async; a sync `fetch_stealth` wrapper
plugs it into the engine ladder.
"""

from __future__ import annotations

import asyncio

from abom81.config import settings
from abom81 import errors

# Automation tells we assert are absent after the page loads.
_LEAK_JS = """() => {
  const r = {};
  r.webdriver = navigator.webdriver === true;
  r.headless_ua = / HeadlessChrome/.test(navigator.userAgent);
  r.no_plugins = (navigator.plugins ? navigator.plugins.length : 0) === 0;
  r.no_languages = !navigator.languages || navigator.languages.length === 0;
  r.cdc = Object.keys(window).some(k => k.startsWith('cdc_') || k.includes('$cdc'));
  r.perm_bug = false;
  r.ua = navigator.userAgent;
  r.platform = navigator.platform;
  r.vendor = navigator.vendor || '';
  r.langs = navigator.languages || [];
  r.hardwareConcurrency = navigator.hardwareConcurrency;
  r.deviceMemory = navigator.deviceMemory;
  try { r.webgl = (() => {
    const c = document.createElement('canvas').getContext('webgl');
    const d = c && c.getExtension('WEBGL_debug_renderer_info');
    return d ? c.getParameter(d.UNMASKED_RENDERER_WEBGL) : '';
  })(); } catch(e) { r.webgl = ''; }
  return r;
}"""


class StealthSession:
    """
    An async Camoufox session with proxy, OS spoof, humanised cursor, and warming.
    Use as an async context manager:

        async with StealthSession(proxy=..., os="macos") as s:
            res = await s.fetch("https://target", warm=True)
    """

    def __init__(self, proxy: str | None = None, os: str = "", locale: str = "en-US",
                 humanize: bool = True, headless: bool = True, geoip: bool = True,
                 block_images: bool = False,  # blocking images is itself a WAF tell
                 persist_domain: str = ""):
        self.proxy = proxy
        self.os = os
        self.locale = locale
        self.humanize = humanize
        self.headless = headless
        self.geoip = geoip and bool(proxy)   # geoip only meaningful behind a proxy
        self.block_images = block_images
        # Persist a per-domain user-data-dir so cookies/localStorage/history age
        # across runs — a returning visitor beats a fresh browser on DataDome/HUMAN
        # session-age scoring. Opt-in (a domain string or ABOM81_PERSIST_PROFILES=1).
        self.persist_domain = persist_domain
        self._cm = None
        self._browser = None

    def _user_data_dir(self) -> str:
        if not self.persist_domain:
            import os as _os
            if _os.getenv("ABOM81_PERSIST_PROFILES", "").lower() not in ("1", "true", "yes"):
                return ""
        from abom81.frontier import registered_domain
        dom = registered_domain(self.persist_domain) if self.persist_domain else "default"
        d = settings.knowledge_dir.parent / "browser_profiles" / dom
        d.mkdir(parents=True, exist_ok=True)
        return str(d)

    def _humanize_value(self):
        # Camoufox only sets the Firefox-side `humanize:maxTime` double when
        # `humanize` is a number. Passing bare `True` leaves maxTime unset, so
        # the browser floods "Value for key 'humanize:maxTime' is not a double"
        # thousands of times and its built-in cursor easing runs degraded. Map
        # True -> a concrete max cursor-travel time (seconds) so the config is
        # well-formed and the easing actually works.
        if self.humanize is True:
            return 1.5
        return self.humanize

    def _launch_options(self) -> dict:
        opts = {"headless": self.headless, "humanize": self._humanize_value(),
                "locale": self.locale, "block_images": self.block_images}
        if self.os:
            opts["os"] = self.os
        if self.proxy:
            opts["proxy"] = _proxy_dict(self.proxy)
            opts["geoip"] = self.geoip
        udd = self._user_data_dir()
        if udd:
            opts["persistent_context"] = True
            opts["user_data_dir"] = udd
        return opts

    async def __aenter__(self):
        from camoufox.async_api import AsyncCamoufox
        self._cm = AsyncCamoufox(**self._launch_options())
        self._browser = await self._cm.__aenter__()
        return self

    async def __aexit__(self, *exc):
        try:
            await self._cm.__aexit__(*exc)
        except Exception:
            pass

    async def _new_page(self):
        # no_viewport avoids the Firefox setDefaultViewport(isMobile) juggler error.
        try:
            return await self._browser.new_page(no_viewport=True)
        except Exception:
            ctx = self._browser.contexts[0] if self._browser.contexts \
                else await self._browser.new_context(no_viewport=True)
            return await ctx.new_page()

    async def fetch(self, url: str, warm: bool = False, wait_selector: str = "",
                    timeout_ms: int = 45000, leak_check: bool = False,
                    use_vault: bool = True) -> dict:
        """
        Load `url` in the stealth browser and return {ok, status, html, engine,
        (leaks, cleared)}. Restores accumulated trust from the vault, waits out
        JS challenges (auto-clear), warms the session when asked, and saves the
        updated trust state back for next time.
        """
        from urllib.parse import urlparse
        host = urlparse(url).netloc
        persistent = bool(self._user_data_dir())
        ctx = None
        from abom81 import vault
        if use_vault and not persistent:
            state = vault.load_state(host)
            try:
                ctx = await self._browser.new_context(no_viewport=True,
                                                      storage_state=state) if state \
                    else await self._browser.new_context(no_viewport=True)
                page = await ctx.new_page()
            except Exception:
                page = await self._new_page()
        else:
            page = await self._new_page()
        from abom81 import cost
        _bspan = cost.browser_span()
        _bspan.__enter__()
        try:
            if warm:
                await self._warm_up(page, url, timeout_ms)
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            cleared = await _await_challenge_clear(page, timeout_ms=min(15000, timeout_ms))
            if wait_selector:
                try:
                    await page.wait_for_selector(wait_selector, timeout=timeout_ms)
                except Exception:
                    pass
            await _human_scroll(page)
            html = await page.content()
            status = resp.status if resp else 200
            cookies, ua = {}, ""
            try:
                for c in await page.context.cookies():
                    cookies[c["name"]] = c["value"]
                ua = await page.evaluate("() => navigator.userAgent")
                from abom81 import cookiejar
                cookiejar.store(url, cookies, ua)
                if use_vault and not persistent:               # persist ALL trust
                    vault.save_state(host, await page.context.storage_state())
            except Exception:
                pass
            out = {"ok": True, "status": status, "html": html, "engine": "camoufox",
                   "url": url, "html_len": len(html), "cookies": cookies,
                   "user_agent": ua, "cleared": cleared}
            if leak_check:
                out["leaks"] = await self.leak_report(page)
            return out
        except Exception as e:
            return {**errors.from_exception(e, url=url, engine="camoufox"), "html": ""}
        finally:
            try:
                _bspan.__exit__(None, None, None)   # record browser seconds
            except Exception:
                pass
            for obj in (page, ctx):
                try:
                    await obj.close()
                except Exception:
                    pass

    async def _warm_up(self, page, url: str, timeout_ms: int):
        """Natural browse before the target: homepage → a couple of internal links,
        with human timing, so behavioural scoring sees an aged session."""
        from urllib.parse import urljoin, urlparse
        origin = f"{urlparse(url).scheme}://{urlparse(url).netloc}/"
        try:
            await page.goto(origin, wait_until="domcontentloaded", timeout=timeout_ms)
            await _await_challenge_clear(page, timeout_ms=min(12000, timeout_ms))
            await page.wait_for_timeout(900)
            await _human_scroll(page)
            hrefs = await page.eval_on_selector_all(
                "a[href]", "els => els.slice(0,40).map(a => a.getAttribute('href'))")
            same = [urljoin(origin, h) for h in (hrefs or [])
                    if h and urlparse(url).netloc in urljoin(origin, h)][:2]
            for link in same:
                try:
                    await page.goto(link, wait_until="domcontentloaded", timeout=timeout_ms)
                    await page.wait_for_timeout(700)
                    await _human_scroll(page)
                except Exception:
                    break
        except Exception:
            pass

    async def leak_report(self, page) -> dict:
        """Assert no automation tells + lint fingerprint coherence."""
        try:
            raw = await page.evaluate(_LEAK_JS)
        except Exception as e:
            return {"checked": False, "error": str(e)[:120]}
        tells = [k for k in ("webdriver", "headless_ua", "no_plugins",
                             "no_languages", "cdc") if raw.get(k)]
        fp = {"user_agent": raw.get("ua", ""), "navigator_platform": raw.get("platform", ""),
              "webgl_renderer": raw.get("webgl", ""), "webdriver": raw.get("webdriver", False),
              "hardware_concurrency": raw.get("hardwareConcurrency"),
              "device_memory": raw.get("deviceMemory")}
        try:
            from abom81 import coherence
            coh = coherence.lint(fp)
        except Exception:
            coh = None
        return {"checked": True, "clean": not tells, "tells": tells,
                "coherent": (coh or {}).get("coherent"),
                "coherence_score": (coh or {}).get("score"),
                "observed": {k: raw.get(k) for k in ("ua", "platform", "webgl",
                                                     "hardwareConcurrency", "deviceMemory")}}


_TRAJ_LOADED = False


def _ensure_trajectories():
    """Load a real mouse-trajectory bank once if ABOM81_MOUSE_TRAJECTORIES points to one."""
    global _TRAJ_LOADED
    if _TRAJ_LOADED:
        return
    _TRAJ_LOADED = True
    import os
    src = os.getenv("ABOM81_MOUSE_TRAJECTORIES")
    if src:
        try:
            from abom81 import humanize
            humanize.load_trajectories(src)
        except Exception:
            pass


_CHALLENGE_MARKERS = ("just a moment", "checking your browser", "cf_chl", "cf-chl",
                      "/cdn-cgi/challenge", "captcha-delivery", "incapsula", "_incapsula_",
                      "kpsdk", "attention required", "verifying you are human")
_CLEARANCE_NAMES = ("cf_clearance", "datadome", "incap_ses", "reese84", "_abck")


async def _await_challenge_clear(page, timeout_ms: int = 15000, poll_ms: int = 1000) -> bool:
    """
    A real browser with a coherent fingerprint often clears Cloudflare/DataDome/
    Incapsula JS challenges on its own within a few seconds. Instead of treating the
    interstitial as a block, poll until the challenge text is gone AND real content
    or a clearance cookie appears. Returns True if it cleared, False on timeout.
    Cheap when there's no challenge (returns almost immediately).
    """
    try:
        html = (await page.content()).lower()
    except Exception:
        return True
    if not any(m in html for m in _CHALLENGE_MARKERS):
        return True                      # no challenge present
    waited = 0
    while waited < timeout_ms:
        await page.wait_for_timeout(poll_ms)
        waited += poll_ms
        try:
            html = (await page.content()).lower()
            cookies = {c["name"] for c in await page.context.cookies()}
        except Exception:
            continue
        challenged = any(m in html for m in _CHALLENGE_MARKERS)
        has_clearance = any(n in cookies for n in _CLEARANCE_NAMES)
        if not challenged and (len(html) > 2000 or has_clearance):
            return True
        if has_clearance and not challenged:
            return True
    return False


async def _human_scroll(page):
    """Drive a full human reading session (mouse trajectory + variable-velocity
    scroll + reading dwells + focus/visibility) — the behavioural signal DataDome /
    HUMAN / reCAPTCHA-v3 score. Best-effort."""
    _ensure_trajectories()
    try:
        from abom81 import humanize
        # Camoufox already eases cursor travel; don't stack a second easing layer.
        await humanize.apply_behavior(page, eased_cursor=True)
    except Exception:
        pass


def _proxy_dict(proxy: str) -> dict:
    """Turn a proxy URL into Camoufox's {server, username, password} form."""
    from urllib.parse import urlparse
    p = urlparse(proxy if "://" in proxy else "http://" + proxy)
    d = {"server": f"{p.scheme}://{p.hostname}:{p.port}" if p.port
         else f"{p.scheme}://{p.hostname}"}
    if p.username:
        d["username"] = p.username
    if p.password:
        d["password"] = p.password
    return d


# ---------------------------------------------------------------------------
# Async one-shot + sync engine adapter
# ---------------------------------------------------------------------------
async def stealth_fetch(url: str, proxy: str | None = None, os: str = "",
                        warm: bool = False, wait_selector: str = "",
                        leak_check: bool = False, timeout_ms: int = 45000,
                        persist: bool = False) -> dict:
    """One-shot stealth fetch: launch a Camoufox session, load `url`, return the result.
    With `persist`, reuse a per-domain aged browser profile across runs."""
    from urllib.parse import urlparse
    pd = urlparse(url).netloc if persist else ""
    try:
        async with StealthSession(proxy=proxy, os=os, persist_domain=pd) as s:
            return await s.fetch(url, warm=warm, wait_selector=wait_selector,
                                 timeout_ms=timeout_ms, leak_check=leak_check)
    except Exception as e:
        return {**errors.from_exception(e, url=url, engine="camoufox"),
                "html": "", "note": "camoufox unavailable — install the 'browsers' extra"}


def fetch_camoufox(url, headers=None):
    """
    Sync engine adapter for the ladder: (url, headers) -> (status, html). Runs the
    async stealth flow in a fresh event loop. Headers are ignored (the browser
    sets coherent ones); a proxy is pulled from the pool if one is configured.
    """
    proxy = None
    try:
        from abom81.proxies import get_proxy
        proxy = get_proxy()
    except Exception:
        proxy = None
    res = asyncio.run(stealth_fetch(url, proxy=proxy, warm=False))
    return res.get("status") or 0, res.get("html", "")


def available() -> bool:
    import importlib.util
    return importlib.util.find_spec("camoufox") is not None
