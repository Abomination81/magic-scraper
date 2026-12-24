"""Offline rules decisions shared by page fetching and discovery."""

from contextlib import asynccontextmanager

import httpx
import pytest

from magic_scraper.discovery import Discovery
from magic_scraper.models import DiscoveryRequest
from magic_scraper.pages.fetch import fetch
from magic_scraper.transport import Transport

ORIGIN = "https://shop.test"
ITEM = ORIGIN + "/products/item"


@asynccontextmanager
async def rules_response(status, body, mime="text/plain", document=None):
    """Serve rules, then the real document when a failed rules lookup falls through."""

    def respond(request):
        assert request.method == "GET"
        if str(request.url) == ORIGIN + "/robots.txt":
            return httpx.Response(status, text=body, headers={"content-type": mime})
        assert document is not None, f"unexpected request {request.url}"
        return httpx.Response(
            document[0],
            content=document[1],
            headers={"content-type": document[2]},
        )

    policy = DiscoveryRequest(url=ITEM, allow_private=True, delay=0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        transport = Transport(policy, client=client)
        yield Discovery(policy, transport=transport)
        assert transport.requests >= 1


@pytest.mark.parametrize(
    "status,body,mime",
    [
        (200, "<html><body>Shop unavailable</body></html>", "text/html"),
        (200, "\ufeff  <!DOCTYPE HTML><title>Maintenance</title>", "text/plain"),
        (200, "<!-- maintenance --><h1>Closed</h1>", "text/html"),
        pytest.param(200, " " * 2048 + "<html>Maintenance</html>", "text/plain", id="padded-html"),
        (301, "", "text/plain"),
        (307, "User-agent: *\nAllow: /", "text/plain"),
    ],
)
async def test_invalid_rules_do_not_gate_the_document(status, body, mime):
    """Failed rules lookups defer only at discovery; fetch still fetches the document."""
    async with rules_response(status, body, mime, document=(403, "Forbidden", "text/plain")) as discovery:
        result = await fetch(discovery, ITEM)
        assert result.state == "forbidden" and result.status_code == 403
        assert ORIGIN not in discovery.robots
        assert discovery.rules_failure(ITEM) == {"state": "invalid_rules_response", "status_code": status}


@pytest.mark.parametrize(
    "status,body,reason",
    [
        (403, "Forbidden", "robots_unavailable"),
        (200, "<html>Unavailable</html>", "robots_unavailable"),
        (301, "", "robots_unavailable"),
        (200, "User-agent: *\nDisallow: /products/", "robots_disallow"),
    ],
)
async def test_drain_records_one_rules_outcome(status, body, reason):
    async with rules_response(status, body) as discovery:
        discovery.enqueue(ITEM)
        await discovery.drain()
        assert discovery.deferred == [{"url": ITEM, "reason": reason}]
        assert discovery.pages == 0


@pytest.mark.parametrize("mime", ["text/plain", "text/html; charset=utf-8"])
async def test_text_rules_still_apply_regardless_of_mime(mime):
    body = "# Applies to <html> pages\nUser-agent: *\nDisallow: /products/\nAllow: /products/public/"
    async with rules_response(200, body, mime) as discovery:
        assert (await fetch(discovery, ITEM)).state == "robots_disallow"
        assert await discovery.robots_allowed(ORIGIN + "/products/public/item")


async def test_redirected_text_rules_with_html_in_a_comment_are_still_enforced():
    def respond(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(302, headers={"Location": "/rules"})
        assert request.url.path == "/rules"
        return httpx.Response(200, html="# Rules for <html> pages\nUser-agent: *\nDisallow: /products/")

    policy = DiscoveryRequest(url=ITEM, allow_private=True, delay=0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        discovery = Discovery(policy, transport=Transport(policy, client=client))
        assert (await fetch(discovery, ITEM)).state == "robots_disallow"
        assert discovery.transport.requests == 2


async def test_partial_rules_cannot_establish_permission():
    async with rules_response(206, "User-agent: *\n") as discovery:
        assert (await fetch(discovery, ITEM)).state == "robots_unavailable"
        assert ORIGIN not in discovery.robots
        assert discovery.rules_failure(ITEM) == {"state": "truncated", "status_code": 206}


@pytest.mark.parametrize("status", [404, 410])
async def test_absent_rules_keep_existing_behavior(status):
    async with rules_response(status, "<html>Missing</html>", "text/html") as discovery:
        assert await discovery.robots_allowed(ITEM)
        assert discovery.robots[ORIGIN] is None
