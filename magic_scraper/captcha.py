"""Captcha handling for the scraping pipeline.

Detects captchas in rendered page HTML and solves them in this order:
1. 2Captcha (its human workers), when ABOM81_2CAPTCHA_KEY is set.
2. Whoever is running the scraper, in a visible browser window, when 2Captcha
   fails, has no key, or does not support the captcha.

A whole-page challenge is cleared in a separate, unrestricted browser, because
the scraping browser refuses the POSTs, navigations and workers that
verification needs. The verified page and its cookies are then carried back.

The outcome is a bounded note for page warnings. The last part names what
solved it, and earlier parts say why a solver failed:
``captcha_turnstile:2captcha``, ``captcha_hcaptcha:2captcha=unsupported:human``,
``captcha_recaptcha:2captcha=no_key:human=timeout``.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from html import unescape
from urllib.parse import parse_qs, urlsplit

from .transport import classify
from .urls import origin, private_host

_RECAPTCHA_IFRAME = re.compile(r"<iframe[^>]*src=[\"'][^\"']*(recaptcha/api2/anchor|recaptcha/enterprise)", re.I)
_RECAPTCHA_V3 = re.compile(r"grecaptcha\.net/(enterprise\.js|api\.js)|data-sitekey=[\"']6L[0-9A-Za-z_-]{20,}", re.I)
_HCAPTCHA = re.compile(r"hcaptcha\.com|data-sitekey=[\"\']?[0-9a-f-]{20,}", re.I)
_TURNSTILE = re.compile(r"challenges\.cloudflare\.com/cdn-cgi/challenge-platform|cf-turnstile|turnstile", re.I)
_SITEKEY = re.compile(r"data-sitekey=[\"']([0-9A-Za-z_-]+)[\"']", re.I)
_RECAPTCHA_FRAME_URL = re.compile(r"<iframe[^>]*src=[\"']([^\"']*recaptcha/[^\"']*)[\"']", re.I)
_ENTERPRISE = re.compile(r"recaptcha/enterprise", re.I)
_INVISIBLE = re.compile(r"data-size=[\"']invisible[\"']|[?&;]size=invisible", re.I)

_SOLVERS = ("2captcha", "human")
_HUMAN_SECONDS = 180
_CLEAR_SECONDS = 20  # for the site to accept a 2Captcha token
_POLL_SECONDS = 1

# One window at a time, so parallel pages never ask for several solves at once.
_human_turn = asyncio.Lock()


def detect(html: str) -> str:
    """Return the captcha family present in rendered page HTML, or empty string."""
    if _RECAPTCHA_IFRAME.search(html):
        return "recaptcha"
    if _HCAPTCHA.search(html):
        return "hcaptcha"
    if _TURNSTILE.search(html):
        return "turnstile"
    if _RECAPTCHA_V3.search(html):
        return "recaptcha"
    return ""


def solved(note: str) -> bool:
    return note.rsplit(":", 1)[-1] in _SOLVERS


class _Failed(Exception):
    """A solver could not finish; the message is a short reason for the note."""


# --- Time limits -----------------------------------------------------------


class _Limit:
    def __init__(self, timeout):
        self.timeout, self.pauses, self.remaining = timeout, 0, 0.0


_limits: ContextVar[tuple[_Limit, ...]] = ContextVar("captcha_time_limits", default=())


@asynccontextmanager
async def time_limit(seconds):
    """asyncio.timeout whose clock stops while a captcha is being solved."""
    async with asyncio.timeout(seconds) as timeout:
        token = _limits.set((*_limits.get(), _Limit(timeout)))
        try:
            yield timeout
        finally:
            _limits.reset(token)


@contextmanager
def _paused_limits():
    clock = asyncio.get_running_loop().time
    # A limit that has already expired is cancelling this task and cannot be moved.
    limits = [limit for limit in _limits.get() if not limit.timeout.expired()]
    for limit in limits:
        if not limit.pauses:
            limit.remaining = limit.timeout.when() - clock()
            limit.timeout.reschedule(None)
        limit.pauses += 1
    try:
        yield
    finally:
        for limit in limits:
            limit.pauses -= 1
            if not limit.pauses:
                limit.timeout.reschedule(clock() + limit.remaining)


# --- 2Captcha --------------------------------------------------------------


def _sitekey(html: str) -> str:
    if match := _SITEKEY.search(html):
        return match.group(1)
    if match := _RECAPTCHA_FRAME_URL.search(html):
        return parse_qs(urlsplit(unescape(match.group(1))).query).get("k", [""])[0]
    return ""


def _buy_token(html: str, url: str, captcha_type: str) -> str:
    """Blocking 2Captcha call; runs in a worker thread."""
    from abom81 import solvers

    if not solvers.available()["twocaptcha"]:
        raise _Failed("no_key")
    if captcha_type not in ("recaptcha", "turnstile"):  # 2Captcha documents no hCaptcha task
        raise _Failed("unsupported")
    sitekey = _sitekey(html)
    if not sitekey:
        raise _Failed("no_sitekey")
    kind, extra = captcha_type, {}
    if captcha_type == "recaptcha":
        if _ENTERPRISE.search(html):
            kind = "recaptcha_enterprise"
        if _INVISIBLE.search(html):
            extra["isInvisible"] = True
    result = solvers.solve_twocaptcha(kind, url, sitekey, **extra)
    if not result.get("ok"):
        error = result.get("error") or {}
        raise _Failed(str(error.get("error_code") or error.get("kind") or "failed").lower())
    return result["token"]


async def _deliver(page, captcha_type: str, token: str, *, callback=True, submit=False) -> None:
    """Hand a token to the page the way its widget would."""
    name = {"turnstile": "cf-turnstile-response", "hcaptcha": "h-captcha-response"}.get(
        captcha_type, "g-recaptcha-response"
    )
    await page.evaluate(
        """([name, token, callback, submit]) => {
            const widget = document.querySelector('[data-sitekey]');
            let fields = [...document.querySelectorAll(`[name="${name}"]`)];
            if (!fields.length) {
                const el = document.createElement('textarea');
                el.name = name;
                el.style.display = 'none';
                (widget?.closest('form') || document.body).appendChild(el);
                fields = [el];
            }
            for (const el of fields) el.value = token;
            const done = callback && widget?.dataset.callback && window[widget.dataset.callback];
            if (typeof done === 'function') done(token);
            else if (submit) fields[0].closest('form')?.requestSubmit();
        }""",
        [name, token, callback, submit],
    )


# --- Separate browser ------------------------------------------------------


@asynccontextmanager
async def _open_page(source, url: str, *, headless: bool):
    """Open url in a fresh browser that starts with the source page's storage."""
    from playwright.async_api import async_playwright

    storage = await source.context.storage_state()
    local = private_host(urlsplit(url).hostname or "")

    async def guard(route):
        host = urlsplit(route.request.url).hostname or ""
        if private_host(host) and not local:
            return await route.abort()
        await route.continue_()

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=headless)
        try:
            context = await browser.new_context(
                storage_state=storage, accept_downloads=False, service_workers="block"
            )
            await context.route("**/*", guard)
            page = await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            yield page
        finally:
            await browser.close()


async def _wait(page, check, seconds: float):
    """Poll until check returns a value twice running, riding out navigations."""
    from playwright.async_api import Error

    clock = asyncio.get_running_loop().time
    end, seen = clock() + seconds, False
    while clock() < end:
        if page.is_closed():
            raise _Failed("window_closed")
        try:
            value = await check()
        except Error:
            value = None
        if value and seen:
            return value
        seen = bool(value)
        await asyncio.sleep(_POLL_SECONDS)
    raise _Failed("timeout")


async def has_text(page) -> bool:
    return bool(await page.evaluate("() => document.body?.innerText.trim() || ''"))


async def _verified(page) -> bool:
    # Some checks are blank pages that reload themselves, so text is required too.
    return classify(200, await page.content(), "text/html") != "challenge" and await has_text(page)


async def _widget_token(page):
    return await page.evaluate(
        """() => [...document.querySelectorAll(
            '[name="g-recaptcha-response"],[name="cf-turnstile-response"],[name="h-captcha-response"]'
        )].map(el => el.value).find(Boolean) || ''"""
    )


async def _carry_back(source, cleared, url: str) -> None:
    from playwright.async_api import TimeoutError as BrowserTimeout

    if origin(cleared.url) != origin(url):
        raise _Failed("left_site")
    try:
        await cleared.wait_for_load_state("networkidle", timeout=5_000)
    except BrowserTimeout:
        pass
    await source.context.add_cookies(await cleared.context.cookies(url))
    # Swap in the verified document. Parsed scripts stay inert, so the site can't blank it again.
    await source.evaluate(
        """html => {
            const verified = new DOMParser().parseFromString(html, 'text/html').documentElement;
            document.replaceChild(document.adoptNode(verified), document.documentElement);
        }""",
        await cleared.content(),
    )


# --- Solvers ---------------------------------------------------------------


async def _twocaptcha(page, html: str, url: str, captcha_type: str, challenge: bool) -> None:
    token = await asyncio.to_thread(_buy_token, html, url, captcha_type)
    if not challenge:
        # Completing an invisible widget usually submits its form, so only fill the field.
        await _deliver(page, captcha_type, token, callback=not _INVISIBLE.search(html))
        return
    async with _open_page(page, url, headless=True) as other:
        await _deliver(other, captcha_type, token, submit=True)
        try:
            await _wait(other, lambda: _verified(other), _CLEAR_SECONDS)
        except _Failed:
            raise _Failed("token_rejected") from None
        await _carry_back(page, other, url)


def _human_seconds() -> float:
    from abom81.config import settings

    value = os.getenv("ABOM81_CAPTCHA_HUMAN_SECONDS") or settings.solvers.get("human_seconds", _HUMAN_SECONDS)
    return float(value)


async def _human(page, html: str, url: str, captcha_type: str, challenge: bool) -> None:
    seconds = _human_seconds()
    if seconds <= 0:
        raise _Failed("off")
    async with _human_turn, _open_page(page, url, headless=False) as window:
        await window.bring_to_front()
        host = urlsplit(url).netloc
        print(f"Solve the captcha for {host} in the browser window ({seconds:g}s).", file=sys.stderr)
        if challenge:
            await _wait(window, lambda: _verified(window), seconds)
            await _carry_back(page, window, url)
        else:
            token = await _wait(window, lambda: _widget_token(window), seconds)
            await _deliver(page, captcha_type, token, callback=not _INVISIBLE.search(html))


def can_solve() -> bool:
    """Whether 2Captcha or a person is set up; without either, a blocked page is left alone."""
    from abom81 import solvers

    return _human_seconds() > 0 or solvers.available()["twocaptcha"]


async def solve_page(page, html: str, *, url: str = "", challenge: bool = False) -> str:
    """Solve the captcha on a live page; returns a status note, or "" without a captcha.

    Pass challenge=True for a whole-page check that its HTML alone does not reveal.
    """
    challenge = challenge or classify(200, html, "text/html") == "challenge"
    # Site-wide checks such as Cloudflare's often name no captcha family.
    captcha_type = detect(html) or ("check" if challenge else "")
    if not captcha_type:
        return ""
    note = f"captcha_{captcha_type}"
    with _paused_limits():
        for name, solver in zip(_SOLVERS, (_twocaptcha, _human)):
            try:
                await solver(page, html, url or page.url, captcha_type, challenge)
                return f"{note}:{name}"
            except _Failed as exc:
                note += f":{name}={str(exc)[:40]}"
            except Exception as exc:
                note += f":{name}={type(exc).__name__[:40]}"
    return note
