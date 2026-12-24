"""
2Captcha suite — captcha solving, fingerprints, cloud browser, proxies.
=======================================================================
2Captcha is four products behind one API key (base https://api.2captcha.com):

  • Captcha solving   — createTask/getTaskResult (Turnstile/reCAPTCHA/DataDome/AWS).
    (The pay-per-solve path lives in solvers.py; this module adds the rest.)
  • Fingerprint API   — GET /fingerprint/random | /generate → a coherent browser
    fingerprint (UA + navigator + screen + WebGL) we can feed to the stealth browser.
  • Browser API       — a cloud headless browser reachable over CDP that runs on
    2Captcha's residential proxies and can AUTO-SOLVE captchas server-side. Connect
    Playwright/patchright to the returned WebSocket and drive it like a local browser.
  • Proxy service     — residential/mobile/ISP gateway (host/port are account-specific;
    provided via config).

All of it is OFF until `ABOM81_2CAPTCHA_KEY` is set; every call returns a
structured error when unconfigured or unsubscribed, so nothing silently spends.
Deterministic control flow. No LLM.
"""

from __future__ import annotations

import os

import httpx

from abom81.config import settings
from abom81 import errors

BASE = "https://api.2captcha.com"


def key() -> str:
    from abom81.solvers import twocaptcha_key

    return twocaptcha_key()


def configured() -> bool:
    return bool(key())


def _get(path: str, params: dict, timeout: int = 30) -> dict:
    k = key()
    if not k:
        return errors.error("config", "2Captcha key not set (ABOM81_2CAPTCHA_KEY)")
    try:
        with httpx.Client(timeout=timeout) as c:
            r = c.get(f"{BASE}{path}", params={"key": k, **params})
            try:
                data = r.json()
            except Exception:
                return errors.error("parse", f"non-JSON from {path}: {r.text[:150]}", status=r.status_code)
            if isinstance(data, dict) and (data.get("errorCode") or data.get("errorId")):
                return errors.error("blocked", f"2Captcha: {data.get('error') or data.get('errorDescription')}",
                                    error_code=data.get("errorCode"))
            return {"ok": True, "data": data}
    except Exception as e:
        return errors.from_exception(e, path=path)


def _post(path: str, body: dict, timeout: int = 30) -> dict:
    k = key()
    if not k:
        return errors.error("config", "2Captcha key not set (ABOM81_2CAPTCHA_KEY)")
    try:
        with httpx.Client(timeout=timeout) as c:
            r = c.post(f"{BASE}{path}", json={"key": k, **body})
            try:
                data = r.json()
            except Exception:
                return errors.error("parse", f"non-JSON from {path}: {r.text[:150]}", status=r.status_code)
            if isinstance(data, dict) and (data.get("errorCode") or data.get("errorId")):
                return errors.error("blocked", f"2Captcha: {data.get('error') or data.get('errorDescription')}",
                                    error_code=data.get("errorCode"))
            return {"ok": True, "data": data}
    except Exception as e:
        return errors.from_exception(e, path=path)


# ---------------------------------------------------------------------------
# Account
# ---------------------------------------------------------------------------
def balance() -> dict:
    """Account balance (via the legacy res.php, which every key supports)."""
    k = key()
    if not k:
        return errors.error("config", "2Captcha key not set (ABOM81_2CAPTCHA_KEY)")
    try:
        with httpx.Client(timeout=20) as c:
            r = c.get("https://2captcha.com/res.php",
                      params={"key": k, "action": "getbalance", "json": 1}).json()
            if str(r.get("status")) == "1":
                return {"ok": True, "balance": float(r["request"])}
            return errors.error("blocked", f"2Captcha: {r.get('request')}")
    except Exception as e:
        return errors.from_exception(e)


# ---------------------------------------------------------------------------
# Fingerprint API
# ---------------------------------------------------------------------------
def fingerprint(tags: str = "", country: str = "", generate: bool = False,
                browser_version: str = "") -> dict:
    """
    Fetch a coherent browser fingerprint (UA + navigator + screen + WebGL).
    `tags` filters platform/browser (e.g. "Windows,Chrome,Desktop"); `country` is
    an ISO-2 code. `generate=True` mints a fresh one instead of sampling the DB.
    Returns {ok, fingerprint:{user_agent, platform, screen, webgl, hardware_*}}.
    """
    path = "/fingerprint/generate" if generate else "/fingerprint/random"
    params = {"format": "chromium"}
    if tags:
        params["tags"] = tags
    if country:
        params["country"] = country
    if browser_version:
        params["browser_version"] = browser_version
    res = _get(path, params)
    if not res.get("ok"):
        return res
    fp = res["data"] or {}
    nav = fp.get("navigator", {})
    return {"ok": True, "fingerprint": {
        "id": fp.get("id"),
        "user_agent": (fp.get("userAgent") or {}).get("value") if isinstance(fp.get("userAgent"), dict) else fp.get("userAgent"),
        "platform": nav.get("platform"),
        "hardware_concurrency": nav.get("hardwareConcurrency"),
        "device_memory": nav.get("deviceMemory"),
        "screen": fp.get("screen"),
        "webgl": fp.get("webgl"),
        "country": fp.get("country"),
    }, "raw": fp}


# ---------------------------------------------------------------------------
# Browser API — cloud headless browser over CDP (residential IP + auto-solve)
# ---------------------------------------------------------------------------
def browser_status() -> dict:
    """Account status/traffic for the cloud Browser API."""
    return _get("/browser", {})


def browser_connection(account_id: str = "", profile_id: str = "", country: str = "",
                       custom_proxy: str = "") -> dict:
    """
    Get a ready CDP WebSocket URL for a 2Captcha cloud browser session. Connect
    Playwright/patchright with connect_over_cdp(uri) and drive it like a local
    browser — it runs on 2Captcha's residential IP and can auto-solve captchas.
    Requires a Browser API subscription + an accountId (create one in the dashboard
    or via POST /browser/accounts). Returns {ok, connection_uri}.
    """
    body: dict = {}
    if account_id:
        body["accountId"] = account_id
    if profile_id:
        body["profileId"] = profile_id
    if country:
        body["country"] = country
    if custom_proxy:
        body["customProxy"] = custom_proxy
    res = _post("/browser/connection", body)
    if not res.get("ok"):
        return res
    d = res["data"] or {}
    return {"ok": True, "connection_uri": d.get("connectionUri"), "raw": d}


def browser_accounts() -> dict:
    """List cloud-browser accounts (and thus available accountIds)."""
    return _get("/browser/accounts", {})


# ---------------------------------------------------------------------------
# Proxy provider (gateway host/port are account-specific → from config/env)
# ---------------------------------------------------------------------------
def proxy_url(session: str = "", country: str = "") -> str | None:
    """
    Build a 2Captcha proxy URL: http://user:pass@host:port. The gateway host/port
    are account-specific, so they come from config/env
    (ABOM81_2CAPTCHA_PROXY_HOST / _PORT / and the proxy username/password).
    Returns None if not fully configured.
    """
    host = os.getenv("ABOM81_2CAPTCHA_PROXY_HOST") or str(settings.proxies.get("twocaptcha_host", "") or "")
    port = os.getenv("ABOM81_2CAPTCHA_PROXY_PORT") or str(settings.proxies.get("twocaptcha_port", "") or "")
    user = os.getenv("ABOM81_PROXY_USERNAME") or str(settings.proxies.get("username", "") or "")
    pw = os.getenv("ABOM81_PROXY_PASSWORD") or str(settings.proxies.get("password", "") or "")
    if not (host and port and user):
        return None
    # 2Captcha encodes session/country in the username on rotating endpoints.
    u = user
    if country:
        u += f"-country-{country}"
    if session:
        u += f"-session-{session}"
    return f"http://{u}:{pw}@{host}:{port}"


async def cloud_fetch(url: str, account_id: str = "", country: str = "",
                      custom_proxy: str = "", autosolve: bool = True,
                      warm: bool = False, timeout_ms: int = 60000) -> dict:
    """
    Fetch `url` through the 2Captcha CLOUD browser over CDP: a hosted headless
    browser that (with a proxy attached) runs on a residential IP and auto-solves
    captchas server-side. Pass `custom_proxy` (or configure a proxy pool) to give
    it an exit IP — without one the cloud browser can't tunnel out. Returns
    {ok, status, html, engine:"2captcha_cloud"} or a structured error.
    """
    if not account_id:
        acc = browser_accounts()
        if acc.get("ok"):
            first = (acc.get("data", {}) or {}).get("data", {}).get("0", {})
            account_id = str(first.get("id", "")) if first else ""
    conn = browser_connection(account_id=account_id, country=country, custom_proxy=custom_proxy)
    if not conn.get("ok"):
        return conn
    uri = conn.get("connection_uri")
    if not uri:
        return errors.error("config", "2Captcha returned no CDP connection URI",
                            hint="check Browser API subscription/accountId")
    try:
        from patchright.async_api import async_playwright
    except Exception as e:
        return errors.from_exception(e, note="patchright not installed (browsers extra)")
    try:
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(uri)
            ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
            page = await ctx.new_page()
            if autosolve:
                try:
                    session = await ctx.new_cdp_session(page)
                    await session.send("Captcha.setAutoSolve",
                                       {"autoSolve": True, "options": [{"type": "*"}]})
                except Exception:
                    pass  # auto-solve is a bonus; navigation still proceeds
            if warm:
                from urllib.parse import urlparse
                origin = f"{urlparse(url).scheme}://{urlparse(url).netloc}/"
                try:
                    await page.goto(origin, wait_until="domcontentloaded", timeout=timeout_ms)
                    await page.wait_for_timeout(1200)
                except Exception:
                    pass
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            html = await page.content()
            status = resp.status if resp else 200
            await browser.close()
            return {"ok": True, "status": status, "html": html, "engine": "2captcha_cloud",
                    "url": url, "html_len": len(html)}
    except Exception as e:
        return {**errors.from_exception(e, url=url, engine="2captcha_cloud"),
                "html": "",
                "hint": "cloud browser needs a proxy exit — attach a custom proxy "
                        "([proxies]) or a 2Captcha proxy plan."}


def available() -> dict:
    """Which 2Captcha products this key can reach (probed lazily by callers)."""
    return {"configured": configured()}
