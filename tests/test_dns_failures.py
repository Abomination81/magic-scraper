"""Separate temporary name-resolution failures from restricted destinations."""

import asyncio
import json
import socket
from unittest.mock import AsyncMock

import httpx
import pytest

from magic_scraper import keychain_results as store
from magic_scraper.keychain import scrape_batch
from magic_scraper.models import DiscoveryRequest
from magic_scraper.page_scrape import scrape_pages
from magic_scraper.transport import Transport


def address(ip):
    return socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)


@pytest.mark.parametrize(
    ("lookup", "reason", "transient"),
    [
        (TimeoutError("sensitive"), "timeout", True),
        (socket.gaierror(socket.EAI_AGAIN, "sensitive"), "temporary_failure", True),
        (socket.gaierror(socket.EAI_NONAME, "sensitive"), "name_not_found", False),
        (socket.gaierror(socket.EAI_FAIL, "sensitive"), "resolver_error", False),
        (OSError("sensitive"), "resolver_error", False),
        ([], "no_addresses", False),
        ([address("8.8.8.8"), address("127.0.0.1")], None, False),
    ],
)
async def test_address_failure_before_any_http(monkeypatch, tmp_path, lookup, reason, transient):
    monkeypatch.setattr(store, "ROOT", tmp_path / "runs")
    resolve = AsyncMock(side_effect=[lookup])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    spec = DiscoveryRequest(url="https://shop.test/item", browser="off", delay=0, max_pages=1)
    requests = AsyncMock(side_effect=AssertionError("Unexpected HTTP request"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(requests)) as client:
        transport = Transport(spec, client=client)
        result = await scrape_pages(spec, use_memory=False, transport=transport)
        assert not await transport.public_address(spec.url)
    failure = result["acquisition_failure"]
    assert result["stop"] == "address_rejected"
    assert failure["stage"] == ("dns" if reason else "address_policy")
    assert failure.get("dns_error") == reason and failure["transient"] is transient
    assert failure["document_trace"] == [] and "sensitive" not in json.dumps(result)
    resolve.assert_awaited_once()
    requests.assert_not_awaited()


async def test_concurrent_lookups_share_one_sanitized_result(monkeypatch):
    spec = DiscoveryRequest(url="https://shop.test/item", browser="off")

    async def resolve(*args, **kwargs):
        await asyncio.sleep(0)
        raise socket.gaierror(socket.EAI_AGAIN, "sensitive")

    lookup = AsyncMock(side_effect=resolve)
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    async with httpx.AsyncClient() as client:
        transport = Transport(spec, client=client)
        assert await asyncio.gather(*(transport.public_address(spec.url) for _ in range(4))) == [False] * 4
        obs = await transport.get(spec.url)
        assert obs.state == "address_rejected" and obs.error == "temporary_failure"
    lookup.assert_awaited_once()


async def test_retry_only_temporary_failure_and_recheck_policy(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "ROOT", tmp_path / "runs")
    urls = ["https://" + host + ".test/item" for host in ("missing", "temporary", "restricted")]
    order = []

    async def resolve(host, *args, **kwargs):
        order.append(host)
        if host == "temporary.test" and order.count(host) == 1:
            raise socket.gaierror(socket.EAI_AGAIN, "retry later")
        if host == "missing.test":
            raise socket.gaierror(socket.EAI_NONAME, "no name")
        return [address("127.0.0.1")]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    send = AsyncMock(side_effect=AssertionError("Unexpected HTTP"))
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    batch = await scrape_batch(urls=urls, render="off")
    assert batch["pending_count"] == batch["transient_count"] == 1
    new = await scrape_batch(retry_from=batch["run_id"], retry_transient_only=True, render="off")
    assert new["processed"] == 1 and not new.get("pending_count")
    assert order[-1] == "temporary.test" and len(order) == 4
    send.assert_not_awaited()


@pytest.mark.parametrize("second", [socket.gaierror(socket.EAI_AGAIN, "sensitive"), [address("127.0.0.1")]])
async def test_rejected_redirect_does_not_inherit_a_response(monkeypatch, second):
    target = "https://destination.test/item"
    spec = DiscoveryRequest(url="https://shop.test/item", allowed_hosts=["destination.test"], delay=0)
    lookup = AsyncMock(side_effect=[[address("8.8.8.8")], second])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)

    def redirect(request):
        assert str(request.url) == spec.url
        return httpx.Response(302, headers={"location": target}, text="source body")

    async with httpx.AsyncClient(transport=httpx.MockTransport(redirect)) as client:
        transport = Transport(spec, client=client)
        obs = await transport.get(spec.url)
        assert transport.requests == 1 and obs.state == "address_rejected"
        assert obs.url == target and obs.requested_url == spec.url
        assert obs.redirects == [spec.url]
        assert obs.status_code is None and not obs.headers and not obs.body
        assert not obs.body_bytes and not obs.content_hash and obs.size == 0
        assert not obs.response_header_pairs and not obs.request_header_pairs
        assert "sensitive" not in obs.error
