"""Standalone captcha solving for one URL, reusing the pipeline solver."""

from __future__ import annotations

import asyncio
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, model_validator

from .models import DiscoveryRequest
from . import captcha
from .urls import origin


class CaptchaRequest(DiscoveryRequest):
    browser: Literal["chromium", "auto"] = "auto"
    force: bool = False
    test_verification_path: str | None = Field(
        default=None,
        pattern=r"^/[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*$",
        max_length=240,
        description=(
            "Loopback tests only. Observe a same-origin POST on this path. The test server must return "
            "an empty 200 after successful verification or an empty 403 after rejection. "
            "In this mode solved reports endpoint acceptance and solver_solved reports the solver's own result."
        ),
    )

    @model_validator(mode="after")
    def _local_test_only(self):
        if self.test_verification_path is not None:
            host = urlsplit(self.url).hostname or ""
            local = host in ("127.0.0.1", "::1", "localhost") or host.endswith(".localhost")
            if not self.allow_private or not local:
                raise ValueError("Test verification requires an explicitly allowed loopback page")
        return self


class _TestReceipt:
    """Observe the test application's verdict without reading credentials or response bodies."""

    def __init__(self, page, request: CaptchaRequest):
        self.page = page
        self.origin = origin(request.url)
        self.endpoint = self.origin + request.test_verification_path
        self.ready = asyncio.Event()
        self.status = None
        self.state = "unobserved"
        page.on("response", self._observe)

    def _observe(self, response):
        if response.url != self.endpoint or response.request.method != "POST":
            return
        req = response.request
        if (
            req.redirected_from is not None
            or req.resource_type not in ("fetch", "xhr")
            or req.frame != self.page.main_frame
            or origin(req.frame.url) != self.origin
        ):
            return
        if self.ready.is_set():
            self.state, self.status = "ambiguous", None
            return
        self.status = response.status
        self.state = "invalid_response"
        if response.headers.get("content-length") == "0":
            self.state = {200: "accepted", 403: "rejected"}.get(response.status, "invalid_response")
        self.ready.set()

    async def report(self, result: dict, timeout: float) -> None:
        try:
            await asyncio.wait_for(self.ready.wait(), timeout)
        except TimeoutError:
            pass
        finally:
            self.page.remove_listener("response", self._observe)
        if origin(self.page.url) != self.origin:
            self.state, self.status = "origin_changed", None
        result.update(
            solver_solved=result["solved"],
            solver_note=result["solve_note"],
            verification={"source": "loopback_test_endpoint", "state": self.state, "http": self.status},
            solved=self.state == "accepted",
            solve_note=f"test_verification:{self.state}",
        )


async def solve_captcha(request: CaptchaRequest) -> dict:
    """Render one URL and solve any captcha found: 2Captcha first, then a person."""
    from .browser_runtime import BrowserRuntime
    from .discovery import Discovery
    from .transport import classify

    discovery = Discovery(request)
    t = discovery.transport
    runtime = BrowserRuntime(request.browser, headless=True)
    try:
        runtime = await runtime.__aenter__()
        browser = runtime.browser
        context = await t.browser_context(browser, service_workers="block", accept_downloads=False)
        try:
            from .worker_policy import new_page

            page = await new_page(context)
            page.set_default_timeout(1000 * request.timeout)
            receipt = _TestReceipt(page, request) if request.test_verification_path else None
            await page.goto(request.url, wait_until="domcontentloaded", timeout=30_000)
            try:
                await page.wait_for_load_state("networkidle", timeout=3_000)
            except Exception:
                pass
            html = await page.content()
            state = classify(200, html, "text/html")
            found = captcha.detect(html)
            note = ""
            if state == "challenge" or request.force or found:
                note = await captcha.solve_page(page, html, url=page.url)
                html = await page.content()
                state = classify(200, html, "text/html")
            solved = captcha.solved(note)
            result = {
                "url": request.url,
                "captcha_found": found or "",
                "solve_note": note,
                "solved": bool(solved),
                "page_state": state,
            }
            if receipt is not None:
                await receipt.report(result, request.timeout)
            if result["solved"]:
                from bs4 import BeautifulSoup

                soup = BeautifulSoup(html, "html.parser")
                title = soup.title.get_text(" ", strip=True) if soup.title else ""
                result["title"] = title[:200]
            return result
        finally:
            await context.close()
    finally:
        await runtime.__aexit__(None, None, None)
        await t.close()
