"""Offline regressions for interrupted rules requests and Chromium response reads."""

import asyncio
from unittest.mock import AsyncMock

import httpcore
import httpx
import pytest
from test_document_failure import paused_document

from magic_scraper.discovery import Discovery
from magic_scraper.models import DiscoveryRequest
from magic_scraper.transport import Transport

ITEM = "https://shop.test/product"


@pytest.mark.parametrize(
    ("phase", "exception", "expected"),
    [
        ("connect_tcp", httpcore.ConnectTimeout, "RulesTcpTimeoutError"),
        ("start_tls", httpcore.ConnectTimeout, "RulesTlsTimeoutError"),
        ("read", httpcore.ReadTimeout, "RulesAwaitHeadersTimeoutError"),
    ],
)
async def test_rules_phase_survives_native_timeout(monkeypatch, phase, exception, expected):
    stream = httpcore.AsyncMockStream([])
    connect = AsyncMock(return_value=stream)
    if phase == "connect_tcp":
        connect.side_effect = exception("private detail")
    else:
        monkeypatch.setattr(stream, phase, AsyncMock(side_effect=exception("private detail")))
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect)

    discovery = Discovery(DiscoveryRequest(url=ITEM, delay=0))
    transport = discovery.transport
    transport.dns["shop.test"] = True
    try:
        assert not await discovery.robots_allowed(ITEM)
        assert transport.requests == connect.await_count == 2
        assert discovery.rules_failure(ITEM) == {
            "state": "network_error",
            "status_code": None,
            "error": expected,
        }
    finally:
        await transport.close()


@pytest.mark.parametrize(("status", "state"), [(429, "rate_limited"), (503, "server_error")])
@pytest.mark.parametrize("limit", ["requests", "deadline"])
async def test_no_retry_budget_preserves_rules_response_and_cooldown(status, state, limit):
    def respond(request):
        assert request.url.path == "/robots.txt"
        return httpx.Response(status, headers={"Retry-After": "10"})

    policy = DiscoveryRequest(url=ITEM, max_requests=1 if limit == "requests" else 2, timeout=30)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as client:
        transport = Transport(policy, client=client)
        transport.dns["shop.test"] = True
        discovery = Discovery(policy, transport=transport)
        async with asyncio.timeout(0.5) as deadline:
            if limit == "deadline":
                transport.collection_deadline = deadline
            assert not await discovery.robots_allowed(ITEM)
        assert transport.requests == 1
        assert discovery.rules_failure(ITEM) == {"state": state, "status_code": status}
        assert transport.access.gate(ITEM) == "rate_limited"


@pytest.mark.parametrize("interruption", ["read_error", "deadline", "cancel"])
async def test_interrupted_chromium_body_spends_received_bytes(monkeypatch, interruption):
    documents, _, reading, closed = paused_document(monkeypatch, 200, {}, stall=interruption != "read_error")
    transport = documents.transport
    url = transport.policy.url
    transport.bytes = transport.policy.max_total_bytes - len(b"partial")
    async with asyncio.timeout(2):
        task = asyncio.create_task(transport.request("GET", url, document_client=documents, retry_attempts=1))
        await reading.wait()
        if interruption == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            result = await task
            expected = "ReadError" if interruption == "read_error" else "DocumentBodyTimeoutError"
            assert (result.error, result.incomplete_status_code) == (expected, 200)
            assert not result.body and not result.body_bytes
    assert closed.is_set() and documents.body_read is None
    assert transport.bytes == transport.policy.max_total_bytes
    assert (await transport.get(url + "/next")).state == "budget_exhausted"
    assert transport.requests == 1
