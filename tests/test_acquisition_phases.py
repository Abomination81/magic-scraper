"""Offline coverage for interrupted HTTPX reads and cancelled browser navigation."""

import asyncio
import json
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from magic_scraper.models import DiscoveryRequest, Observation
from magic_scraper.page_extract import selectors
from magic_scraper.page_scrape import scrape_pages
from magic_scraper.pages.render import render_page
from magic_scraper.transport import Transport, report_observation

URL = "https://store.invalid/detail?pid=12"


class InterruptedBody(httpx.AsyncByteStream):
    def __init__(self, *, stall=False):
        self.stall = stall

    async def __aiter__(self):
        yield b"private partial data"
        if self.stall:
            await asyncio.Event().wait()
        raise httpx.ReadError("private failure")


def policy():
    return DiscoveryRequest(url=URL, allow_private=True, delay=0, timeout=0.3, max_pages=1)


async def scrape_fixture(handler):
    spec = policy()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        transport = Transport(spec, client=client)
        return await scrape_pages(spec, use_memory=False, transport=transport)


@pytest.mark.parametrize("rules", [True, False])
async def test_timeout_before_and_after_headers_have_different_receipts(rules):
    async def run(after_headers):
        async def serve(request):
            if not rules and request.url.path == "/robots.txt":
                return httpx.Response(200, text="User-agent: *\nAllow: /")
            assert request.url.path == ("/robots.txt" if rules else "/detail")
            if not after_headers:
                await asyncio.Event().wait()
            return httpx.Response(200, stream=InterruptedBody(stall=True))

        result = await scrape_fixture(serve)
        assert result["pages"] == 0
        return result["acquisition_failure"]

    before, during = await asyncio.gather(run(False), run(True))
    assert before["stage"] == ("site_rules" if rules else "before_headers")
    assert during["stage"] == ("site_rules" if rules else "response_body")
    assert before["transient"] and not during["transient"]
    for failure, incomplete in ((before, False), (during, True)):
        hop = failure["rules"] if rules else failure["document_trace"][-1]
        assert hop["state"] == "network_error" and hop["error"] == "TimeoutError"
        assert hop["status_code"] == (200 if incomplete else None)
        assert hop.get("body_incomplete", False) is incomplete
        assert "private" not in json.dumps(failure)


@pytest.mark.parametrize("status", [404, 410])
async def test_incomplete_missing_rules_never_authorize_document(status):
    def serve(request):
        assert request.url.path == "/robots.txt"
        return httpx.Response(status, stream=InterruptedBody())

    result = await scrape_fixture(serve)
    assert result["stop"] == "robots_unavailable"
    failure = result["acquisition_failure"]
    assert failure["document_trace"] == []
    assert failure["rules"] == {
        "state": "network_error",
        "status_code": status,
        "body_incomplete": True,
        "error": "ReadError",
    }


@pytest.mark.parametrize(
    "status,headers,state",
    [
        (401, {}, "authentication_required"),
        (511, {}, "authentication_required"),
        (403, {}, "forbidden"),
        (429, {"retry-after": "120"}, "rate_limited"),
        (200, {"cf-mitigated": "challenge"}, "challenge"),
    ],
)
async def test_incomplete_denial_keeps_policy_without_retry_or_stale_evidence(status, headers, state):
    def serve(request):
        return httpx.Response(status, headers={**headers, "X-Secret": "private"}, stream=InterruptedBody())

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        transport = Transport(policy(), client=client)
        result = await transport.request("GET", URL, retain_bytes=True)
        assert result.state == state and result.status_code == result.incomplete_status_code == status
        assert result.headers == headers and result.error == "ReadError"
        assert not result.body and not result.body_bytes and not result.size
        assert "private" not in json.dumps(report_observation(result))
        assert transport.access.gate(URL) == state
        gated = await transport.get(URL)
        assert gated.state == state and gated.status_code is gated.incomplete_status_code is None
        assert transport.requests == 1


async def test_incomplete_rules_cooldown_reports_site_rules():
    def serve(request):
        assert request.url.path == "/robots.txt"
        return httpx.Response(429, headers={"Retry-After": "120"}, stream=InterruptedBody())

    result = await scrape_fixture(serve)
    assert result["stop"] == "rate_limited" and result["requests"] == 1
    failure = result["acquisition_failure"]
    assert failure["stage"] == "site_rules" and failure["document_trace"] == []
    assert failure["rules"]["status_code"] == 429 and failure["rules"]["body_incomplete"]


@pytest.mark.parametrize("attempts", [1, 2])
async def test_incomplete_status_is_local_to_the_attempt_and_request(attempts):
    steps = iter(["partial", "connect"][:attempts] + ["success"])

    def serve(request):
        match next(steps):
            case "partial":
                return httpx.Response(200, stream=InterruptedBody())
            case "connect":
                raise httpx.ConnectTimeout("private failure")
            case "success":
                return httpx.Response(200, text="complete")

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        transport = Transport(policy(), client=client)
        failed = await transport.request("GET", URL, retry_attempts=attempts, retain_bytes=True)
        assert failed.state == "network_error" and failed.status_code is None
        assert failed.error == ("ReadError" if attempts == 1 else "ConnectTimeout")
        assert failed.incomplete_status_code == (200 if attempts == 1 else None)
        assert not failed.body and not failed.body_bytes
        fresh = await transport.get(URL, refresh=True)
        assert fresh.body == "complete" and fresh.incomplete_status_code is None
        assert "incomplete_status_code" not in report_observation(fresh)
        assert transport.requests == attempts + 1


@pytest.mark.parametrize(
    "script", ["location.replace('/next')", "setTimeout(()=>location.replace('/next'),50)"]
)
async def test_refused_secondary_navigation_preserves_admitted_dom(script):
    api = pytest.importorskip("playwright.async_api")
    spec = DiscoveryRequest(url=URL, browser="chromium", max_pages=1)
    source = Observation(
        url=URL,
        requested_url=URL,
        status_code=200,
        state="accessible",
        body=f"<main><p>sku-123</p></main><script>{script}</script>",
    )
    async with (
        api.async_playwright() as pw,
        httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: pytest.fail("unexpected HTTP request"))
        ) as client,
    ):
        if not Path(pw.chromium.executable_path).is_file():
            pytest.skip("Chromium not installed")
        browser = await pw.chromium.launch()
        try:
            transport = Transport(spec, client=client)
            transport.browser_context = partial(transport.browser_context, offline=True)
            replay = SimpleNamespace()
            async with asyncio.timeout(8):
                parsed, failure, _ = await render_page(
                    SimpleNamespace(browser=browser),
                    SimpleNamespace(transport=transport, request=spec),
                    source,
                    URL,
                    selectors("main", {"sku": "p"}, ""),
                    "",
                    0,
                    [],
                    1,
                    replay=replay,
                )
            assert not failure and transport.requests == 0
            assert parsed.sections["diagnostics"] == [
                {"type": "document", "host": "store.invalid", "reason": "additional_navigation", "count": 1}
            ]
            assert parsed.sections["records"] == [{"sku": "sku-123"}]
            assert "<p>sku-123</p>" in replay.rendered_html
        finally:
            await browser.close()
