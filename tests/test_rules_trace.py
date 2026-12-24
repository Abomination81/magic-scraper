"""Exercise HTTPX's real trace callbacks without opening sockets."""

import asyncio
import socket
from unittest.mock import AsyncMock

import httpcore
import httpx
import pytest

from magic_scraper.discovery import Discovery
from magic_scraper.models import DiscoveryRequest
from magic_scraper.page_scrape import scrape_pages
from magic_scraper.transport import Transport

ITEM = "https://shop.test/item"
RULES = "https://shop.test/robots.txt"


@pytest.fixture
async def policy(monkeypatch):
    addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 0))]
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(return_value=addresses))
    return DiscoveryRequest(url=ITEM, max_pages=1, timeout=0.3, delay=0)


@pytest.mark.parametrize(
    "phase,error",
    [
        ("connect_tcp", "RulesTcpTimeoutError"),
        ("start_tls", "RulesTlsTimeoutError"),
        ("write", "RulesSendTimeoutError"),
        ("read", "RulesAwaitHeadersTimeoutError"),
    ],
)
async def test_rules_deadline_reaches_failure_receipt(monkeypatch, policy, phase, error):
    async def stall(*args, **kwargs):
        await asyncio.Event().wait()

    stream = httpcore.AsyncMockStream([])
    connect = AsyncMock(return_value=stream)
    if phase == "connect_tcp":
        connect.side_effect = stall
    else:
        monkeypatch.setattr(stream, phase, stall)
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect)

    result = await scrape_pages(policy, use_memory=False)
    failure = result["acquisition_failure"]
    assert result["requests"] == connect.await_count == 2
    assert result["stop"] == "robots_unavailable" and failure["document_trace"] == []
    assert failure["rules"] == {"state": "network_error", "status_code": None, "error": error}
    assert failure["diagnosis"]["problem"] == "rules_no_headers" and failure["transient"]


async def test_rules_body_timeout_keeps_denial(monkeypatch, policy):
    stream = httpcore.AsyncMockStream([])
    stream.read = AsyncMock(
        side_effect=[b"HTTP/1.1 403 Forbidden\r\nContent-Length: 5\r\n\r\n", TimeoutError()]
    )
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", AsyncMock(return_value=stream))
    discovery = Discovery(policy)
    try:
        assert not await discovery.robots_allowed(ITEM)
        assert discovery.transport.requests == 1
        assert discovery.rules_failure(ITEM) == {
            "state": "forbidden",
            "status_code": 403,
            "body_incomplete": True,
            "error": "RulesBodyTimeoutError",
        }
    finally:
        await discovery.transport.close()


@pytest.mark.parametrize(
    "final_events", [(), ("connection.connect_tcp.started", "connection.connect_tcp.complete")]
)
async def test_final_attempt_does_not_inherit_phase_or_trace_data(monkeypatch, policy, final_events):
    attempts = []

    async def send(client, request, **kwargs):
        assert request.method == "GET" and str(request.url) == RULES
        trace = request.extensions["trace"]
        attempts.append(request.url)
        if len(attempts) == 1:
            await trace("connection.start_tls.started", {})
        else:
            for event in final_events:
                await trace(event, {})
            await trace("unknown.private.started", {"value": "sensitive"})
        raise TimeoutError("sensitive")

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    result = await scrape_pages(policy, use_memory=False)
    assert len(attempts) == 2
    assert result["acquisition_failure"]["rules"]["error"] == "TimeoutError"
    assert "sensitive" not in str(result)


async def test_only_default_rules_get_is_traced(monkeypatch, policy):
    async def send(client, request, **kwargs):
        assert "trace" not in request.extensions
        raise TimeoutError()

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    async with httpx.AsyncClient() as client:
        injected = Transport(policy, client=client)
        assert (await injected.request("GET", RULES, retry_attempts=1)).error == "TimeoutError"
        default = Transport(policy)
        try:
            assert (await default.request("GET", ITEM, retry_attempts=1)).error == "TimeoutError"
            obs = await default.request("GET", RULES, document_client=client, retry_attempts=1)
            assert obs.error == "TimeoutError"
        finally:
            await default.close()
