"""Distinguish the last HTTP response from cooldowns and genuine product pages."""

import httpx
import pytest

from magic_scraper.models import DiscoveryRequest
from magic_scraper.transport import Transport, classify


@pytest.mark.parametrize(
    ("code", "expected"), [(523, "server_error"), (503, "server_error"), (429, "rate_limited")]
)
async def test_retry_deadline_does_not_relabel_server_error(code, expected):
    url = "http://127.0.0.1/robots.txt"
    calls = []

    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(code, headers={"Retry-After": "200"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        transport = Transport(DiscoveryRequest(url=url, allow_private=True, delay=0), client=client)
        first = await transport.get(url)
        assert (first.state, first.status_code) == (expected, code)
        assert transport.access.gate(url) == "rate_limited"
        second = await transport.get(url + "?next")
        assert second.state == "rate_limited" and second.status_code is None
        assert calls == ["/robots.txt"]
        await transport.close()


def test_continue_prompt_needs_both_heading_and_button():
    heading = '<h4 role="heading">To continue, please click the “Continue shopping” button below.</h4>'
    button = '<button type="submit">Continue shopping</button>'
    assert classify(200, heading + button, "text/html") == "challenge"
    for fragment in (heading, "<h1>Shopping cart</h1>" + button, f"<pre>{heading + button}</pre>"):
        assert classify(200, fragment, "text/html") == "accessible"
