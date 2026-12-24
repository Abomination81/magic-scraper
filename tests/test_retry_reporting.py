from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from magic_scraper.browser_document import ChromiumDocuments
from magic_scraper.models import DiscoveryRequest, Observation
from magic_scraper.pages.fetch import fetch
from magic_scraper.transport import Transport


@pytest.mark.parametrize(
    ("state", "sent"),
    [("circuit_open", False), ("budget_exhausted", False), ("accessible", True), ("network_error", True)],
)
async def test_retry_reporting_counts_only_dispatched_document_requests(state, sent):
    url = "https://shop.test/item"
    transport = Mock(requests=0, policy=SimpleNamespace(max_requests=2))
    transport.in_scope.return_value = True
    transport.public_address = AsyncMock(return_value=True)
    transport._remaining_bytes.return_value = 1024
    discovery = SimpleNamespace(transport=transport, robots_allowed=AsyncMock(return_value=True))
    documents = ChromiumDocuments(None, transport)
    first = Observation(url=url, requested_url=url, state="network_error", error="NetworkError")
    second = Observation(
        url=url, requested_url=url, state=state, error="ReadError" if state == "network_error" else ""
    )

    async def request(method, target, **options):
        if not documents.requests:
            transport.requests += 1
            documents.requests += 1
            documents.retryable_failure = True
            return first
        if sent:
            documents.requests += 1
        # Another request can spend the shared budget during the retry delay.
        if sent or state == "budget_exhausted":
            transport.requests += 1
        return second

    transport.request = AsyncMock(side_effect=request)
    assert await fetch(discovery, url, documents=documents) is second
    assert transport.request.await_count == 2
    assert documents.retried_errors == ({"NetworkError": 1} if sent else {})


@pytest.mark.parametrize("browser", [False, True])
async def test_local_backoff_over_timeout_preserves_network_error(monkeypatch, browser):
    url = "https://shop.test/item"
    monkeypatch.setattr("magic_scraper.transport.random.random", lambda: 0.9)
    monkeypatch.setattr("magic_scraper.transport.time", SimpleNamespace(monotonic=lambda: 100.0))
    transport = Transport(DiscoveryRequest(url=url, timeout=0.1, delay=0), client=Mock())
    transport.public_address = AsyncMock(return_value=True)
    documents = ChromiumDocuments(None, transport)

    def interrupted(*args, **kwargs):
        if browser:
            documents.requests += 1
            documents.retryable_failure = True
        raise httpx.ReadError("interrupted")

    if browser:
        documents.stream = interrupted
        discovery = SimpleNamespace(transport=transport, robots_allowed=AsyncMock(return_value=True))
        result = await fetch(discovery, url, documents=documents)
    else:
        transport.client.stream = interrupted
        result = await transport.get(url)
    assert (result.state, result.error) == ("network_error", "ReadError")
    assert transport.requests == 1 and not documents.retried_errors
    assert not transport.access.gate(url)
    other = await transport.get(url + "/next")
    assert (other.state, other.error) == ("network_error", "NetworkBackoffError")
    assert transport.requests == 1 and not transport.access.gate(url)
