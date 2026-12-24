"""Exercise HTTP Location handling through the page fetcher without network I/O."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from magic_scraper.models import DiscoveryRequest
from magic_scraper.pages.fetch import fetch
from magic_scraper.transport import Transport


async def redirected(location, start="/p/view?prev=1"):
    origin = "https://shop.test"
    requests = []

    def respond(request):
        requests.append(request.url.raw_path.decode("ascii"))
        if len(requests) == 1:
            return httpx.Response(302, headers={"Location": location})
        return httpx.Response(200, html='<a href="/other">Other</a>')

    policy = DiscoveryRequest(url=origin + start, delay=0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        transport = Transport(policy, client=client)
        transport.public_address = AsyncMock(return_value=True)
        discovery = SimpleNamespace(transport=transport, robots_allowed=AsyncMock(return_value=True))
        result = await fetch(discovery, policy.url)
        checked = [call.args[0] for call in discovery.robots_allowed.await_args_list]
    return result, requests, checked


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("?", "/p/view"),
        ("?#section", "/p/view"),
        ("a//b%2Fc", "/p/a//b%2Fc"),
        ("%252E%252E/sku%2F01", "/p/%252E%252E/sku%2F01"),
        ("%2E%2e/item", "/item"),
        ("../x/..//other.test/item", "//other.test/item"),
        ("/x//.%2e/y/%2E", "/x/y/"),
        ("https://shop.test/a/%2e./b%2Ehtml?q=%2F&q=two", "/b%2Ehtml?q=%2F&q=two"),
        ("//shop.test/a//%2e/b%2f01", "/a//b%2f01"),
        ("?id=1&id=2&next=%2E%2E%2F", "/p/view?id=1&id=2&next=%2E%2E%2F"),
    ],
)
async def test_redirect_target_is_checked_before_dispatch(location, expected):
    result, requests, checked = await redirected(location)
    assert result.state == "accessible"
    assert requests == ["/p/view?prev=1", expected]
    assert checked[1] == "https://shop.test" + expected + ("#section" if "#" in location else "")


async def test_relative_redirect_preserves_empty_segments_in_base():
    _, requests, _ = await redirected("next//part", "/dir//view")
    assert requests == ["/dir//view", "/dir//next//part"]


@pytest.mark.parametrize(
    ("location", "state"),
    [
        ("//outside.test/a/%2e%2e/item", "out_of_scope"),
        ("https://user@shop.test/path", "invalid_redirect"),
        ("ftp://shop.test/path", "invalid_redirect"),
        ("/checkout/%2e%2e/item", "potential_write_action"),
        ("/p/sub/%2E%2E/view?prev=1", "redirect_loop"),
        ("#only", "redirect_loop"),
    ],
)
async def test_redirect_stops_without_another_request(location, state):
    result, requests, _ = await redirected(location)
    assert result.state == state
    assert requests == ["/p/view?prev=1"]
