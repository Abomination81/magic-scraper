"""A Chromium protocol error may spend the existing retry on an anonymous GET."""

from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from magic_scraper.browser_document import ChromiumDocuments
from magic_scraper.browser_runtime import BrowserRuntime
from magic_scraper.discovery import Discovery
from magic_scraper.models import DiscoveryRequest
from magic_scraper.page_extract import selectors
from magic_scraper.pages.fetch import fetch
from magic_scraper.pages.render import render_page
from magic_scraper.transport import Transport

URL = "https://shop.test/product"


def setup_delivery(monkeypatch, respond, runtime=None, **policy):
    request = DiscoveryRequest(url=URL, browser="chromium", delay=0, **policy)
    transport = Transport(request)
    transport.public_address = AsyncMock(return_value=True)
    discovery = Discovery(request, transport=transport)
    discovery.robots_allowed = AsyncMock(return_value=True)
    docs = ChromiumDocuments(runtime, transport)
    if not runtime:
        docs.context = AsyncMock()
        docs.context.cookies.return_value = []

    async def broken(url, headers):
        docs.url, docs.headers = url, headers
        docs.requests += 1
        docs.failure_reason = "net::ERR_HTTP2_PROTOCOL_ERROR"
        docs.retryable_failure = True
        raise httpx.NetworkError("first document failed")

    monkeypatch.setattr(docs, "_begin", broken)
    monkeypatch.setattr(
        "magic_scraper.browser_recovery.document_client",
        lambda timeout: httpx.AsyncClient(transport=httpx.MockTransport(respond), timeout=timeout),
    )

    def no_request(req):
        pytest.fail("unexpected shared client request")

    monkeypatch.setattr(transport.client, "_transport_for_url", lambda url: httpx.MockTransport(no_request))
    return discovery, docs


@pytest.mark.parametrize("csp", [False, True])
async def test_single_retry_render_in_chromium(monkeypatch, csp):
    api = pytest.importorskip("playwright.async_api")
    async with api.async_playwright() as pw:
        if not Path(pw.chromium.executable_path).is_file():
            pytest.skip("Chromium not installed")

    hits = []

    def respond(req):
        hits.append(str(req.url))
        assert req.method == "GET"
        if req.url.path == "/product":
            assert "cookie" not in req.headers
            return httpx.Response(
                302,
                headers=[
                    ("Location", "/item"),
                    ("Set-Cookie", "redir=first; Secure"),
                    ("Set-Cookie", "old=remove; Secure"),
                ],
            )
        assert req.url.path == "/item"
        assert set(req.headers["Cookie"].split("; ")) == {"redir=first", "old=remove"}
        return httpx.Response(
            200,
            headers=[
                ("Content-Type", "text/html"),
                ("Set-Cookie", "a=one; Secure"),
                ("Set-Cookie", "b=two; Secure"),
                ("Set-Cookie", "old=; Max-Age=0; Secure"),
                ("x-unrelated", "x" * 40000),
                *(
                    [
                        ("Content-Security-Policy", "script-src 'none'"),
                        ("Content-Security-Policy", "img-src 'self'"),
                    ]
                    if csp
                    else []
                ),
            ],
            content=b"""<html><title>unchanged</title><body>
        <h1>Testing</h1><script>if (document.cookie.includes('a=one') && document.cookie.includes('b=two') && document.cookie.includes('redir=first') && !document.cookie.includes('old=') && !document.cookie.includes('rules='))
        document.title='read both';</script></body></html>""",
        )

    async with BrowserRuntime("chromium") as runtime:
        discovery, docs = setup_delivery(monkeypatch, respond, runtime)
        discovery.transport.client.cookies.set("rules", "private", domain="shop.test", path="/")
        await docs._setup_page()
        await docs.close_page()
        trace = []
        try:
            obs = await fetch(discovery, URL, documents=docs, trace=trace)
            assert obs.state == "accessible" and obs.engine == "httpx"
            assert [hop.get("transport") for hop in trace] == [None, "httpx", "httpx"]
            page, failure, _ = await render_page(
                runtime, discovery, obs, obs.url, selectors("", {}, ""), "", 0, [], 1, documents=docs
            )
            assert not failure and page.title == ("unchanged" if csp else "read both")
            assert docs.recovery_headers == {}
            assert docs.requests == discovery.transport.requests == 3 and docs.committed == 1
            assert docs.http_requests == 2 and docs.retried_errors == {"NetworkError": 1}
            assert hits == [URL, "https://shop.test/item"]
            assert discovery.robots_allowed.await_count == 2
        finally:
            await docs.close()
            await discovery.transport.close()


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (403, "forbidden"),
        (429, "rate_limited"),
        (404, "not_found"),
        (503, "server_error"),
        (302, "out_of_scope"),
        (200, "truncated"),
    ],
)
async def test_no_further_retry_or_render(monkeypatch, code, expected):
    hits = []

    def respond(req):
        hits.append(str(req.url))
        return httpx.Response(
            code,
            headers={"Location": "https://outside.test/"} if code == 302 else {},
            content=b"x" * 2048 if code == 200 else b"",
        )

    discovery, docs = setup_delivery(monkeypatch, respond, max_response_bytes=1024)
    try:
        obs = await fetch(discovery, URL, documents=docs)
        assert obs.state == expected and hits == [URL]
        assert docs.committed == 0 and docs.http_requests == 1 and discovery.transport.requests == 2
    finally:
        await discovery.transport.close()


@pytest.mark.parametrize("guard", ["headers", "profile", "cookies", "previous", "budget", "native", "custom"])
async def test_no_transport_change_for_stateful_request(monkeypatch, guard):
    discovery, docs = setup_delivery(
        monkeypatch,
        lambda req: pytest.fail("unexpected network request"),
        max_requests=1 if guard == "budget" else 2,
    )
    t = discovery.transport
    if guard == "cookies":
        docs.context.cookies.return_value = [{"name": "active"}]
    if guard == "previous":
        docs.requests = 1
    if guard == "custom":
        t.owns_client = False
    if guard == "profile":
        t.policy.access_profile = "test"
    if guard == "native":
        t.native = Mock(operation_key=Mock(return_value=""), headers=Mock(return_value={}))
        t.native.attempted = lambda *args: None
    try:
        obs = await fetch(discovery, URL, documents=docs, htmx=guard == "headers")
        assert obs.state == "network_error" and docs.http_requests == 0
        assert t.requests == t.policy.max_requests
    finally:
        t.native = None
        t.owns_client = True
        await t.close()


async def test_circuit_open_between_attempts(monkeypatch):
    discovery, docs = setup_delivery(monkeypatch, lambda req: pytest.fail("unexpected GET"))
    discovery.transport.failures["shop.test"] = 2
    trace = []
    try:
        obs = await fetch(discovery, URL, documents=docs, trace=trace)
        assert obs.state == "circuit_open" and obs.engine != "httpx"
        assert docs.requests == discovery.transport.requests == 1 and not docs.http_requests
        assert "transport" not in trace[-1] and not docs.retried_errors
    finally:
        await discovery.transport.close()


async def test_overall_deadline_preserves_original_document_failure(monkeypatch):
    import asyncio

    discovery, docs = setup_delivery(monkeypatch, lambda req: pytest.fail("insufficient time for retry"))
    try:
        async with asyncio.timeout(5) as deadline:
            discovery.transport.collection_deadline = deadline
            trace = []
            obs = await fetch(discovery, URL, documents=docs, trace=trace)
            assert obs.state == "network_error" and docs.requests == 1 and len(trace) == 1
            assert trace[0]["browser_reason"] == "net::ERR_HTTP2_PROTOCOL_ERROR"
    finally:
        await discovery.transport.close()


async def test_overall_deadline_preserves_failed_rules_diagnosis(monkeypatch):
    import asyncio

    seen = []

    async def stalled(request):
        seen.append(str(request.url))
        raise httpx.ConnectTimeout("network unavailable")

    request = DiscoveryRequest(url=URL, browser="chromium", timeout=60, delay=0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(stalled)) as client:
        transport = Transport(request, client=client)
        transport.public_address = AsyncMock(return_value=True)
        discovery = Discovery(request, transport=transport)
        async with asyncio.timeout(20) as deadline:
            transport.collection_deadline = deadline
            obs = await fetch(discovery, URL)
        assert seen == ["https://shop.test/robots.txt"]
        assert obs.state == "robots_unavailable"
        assert discovery.rules_failure(URL)["state"] == "network_error"


async def test_budget_check_repeated_after_protocol_preparation(monkeypatch):
    import asyncio

    discovery, docs = setup_delivery(
        monkeypatch, lambda req: pytest.fail("no time to dispatch retry"), timeout=0.5
    )

    async def delayed_lookup():
        await asyncio.sleep(0.38)
        return []

    docs.context.cookies.side_effect = delayed_lookup
    try:
        async with asyncio.timeout(0.81) as deadline:
            discovery.transport.collection_deadline = deadline
            obs = await fetch(discovery, URL, documents=docs)
            assert obs.error == "NetworkError" and docs.requests == 1 and not docs.http_requests
            assert not docs.retried_errors
    finally:
        await discovery.transport.close()


async def test_redirect_back_to_chromium_respects_browser_cookie_scope(monkeypatch):
    api = pytest.importorskip("playwright.async_api")
    async with api.async_playwright() as pw:
        if not Path(pw.chromium.executable_path).is_file():
            pytest.skip("Chromium not installed")

    target = "https://www.shop.test/item"

    def redirect(req):
        assert str(req.url) == URL
        return httpx.Response(
            302,
            headers=[
                ("location", target),
                ("set-cookie", "domain=ok; Domain=shop.test; Path=/; Secure"),
                ("set-cookie", "host=only; Path=/; Secure"),
            ],
        )

    async with BrowserRuntime("chromium") as runtime:
        discovery, docs = setup_delivery(monkeypatch, redirect, runtime, allowed_hosts=["www.shop.test"])
        await docs._setup_page()
        await docs.close_page()
        rules = []

        def rules_only(req):
            assert req.url.path == "/robots.txt"
            rules.append((req.url.host, req.headers.get("cookie")))
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")

        monkeypatch.setattr(
            discovery.transport.client, "_transport_for_url", lambda url: httpx.MockTransport(rules_only)
        )
        del discovery.robots_allowed
        first = docs._begin
        inspected = []

        async def begin(url, headers):
            if url == URL:
                return await first(url, headers)
            await docs.close_page()
            assert url == target
            # Inspect what the destination can actually read, including host-only scoping.
            tab = await docs.context.new_page()
            try:
                await tab.route(
                    "**/*",
                    lambda route: route.fulfill(status=200, content_type="text/html", body="<p>item</p>"),
                )
                await tab.goto(url)
                inspected.append(await tab.evaluate("document.cookie"))
            finally:
                await tab.close()
            docs.requests += 1
            return {"responseStatusCode": 204}

        docs._begin = begin
        try:
            obs = await fetch(discovery, URL, documents=docs)
            assert obs.engine == "chromium" and obs.status_code == 204
            assert inspected == ["domain=ok"]
            assert {c["name"] for c in await docs.context.cookies([URL])} == {"domain", "host"}
            assert discovery.transport.requests == 5
            assert rules == [("shop.test", None), ("www.shop.test", None)]
            assert not list(discovery.transport.client.cookies.jar)
        finally:
            await docs.close()
            await discovery.transport.close()
