"""Offline regressions for ordinary Chromium document requests and shutdown."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from magic_scraper.browser_document import ChromiumDocuments
from magic_scraper.pages.fetch import fetch
from test_document_diagnostics import URL, failed_documents


@pytest.mark.parametrize("reason", ["AccessDenied", "BlockedByResponse", "BlockedByClient"])
async def test_block_at_response_deadline_cannot_trigger_retry(monkeypatch, reason):
    documents = failed_documents(monkeypatch, ({"responseErrorReason": reason}, None))
    discovery = SimpleNamespace(transport=documents.transport, robots_allowed=AsyncMock(return_value=True))
    wait = asyncio.wait

    async def deadline(*args, **kwargs):
        # The browser has reported the block, but the waiting task loses the deadline race.
        await wait(*args, **kwargs)
        raise TimeoutError

    monkeypatch.setattr(asyncio, "wait", deadline)
    trace = []
    result = await fetch(discovery, URL, documents=documents, trace=trace)
    assert documents.transport.requests == documents.requests == 1
    assert result.state == "network_error" and result.error == "ChromiumBlockedError"
    assert trace[0]["browser_reason"] == reason
    assert not documents.retried_errors


async def test_denial_survives_header_conversion_failure(monkeypatch):
    event = {
        "responseStatusCode": 429,
        "responseHeaders": [
            {"name": "Retry-After", "value": "120"},
            {"name": "X-Detail", "value": "outside Latin-1: €"},
        ],
    }
    documents = failed_documents(monkeypatch, (event, None))
    documents._body = AsyncMock(return_value=b"limited")
    transport = documents.transport
    result = await transport.request("GET", URL, document_client=documents, retry_attempts=1)
    assert (result.status_code, result.state) == (429, "rate_limited")
    assert result.headers == {"retry-after": "120"}
    assert transport.access.gate(URL) == "rate_limited"
    assert transport.requests == 1 and documents.page is None


async def test_cancelled_app_wait_settles_on_page_close():
    pytest.importorskip("playwright.async_api")
    started, closed, settled = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def wait_for_function(*args, **kwargs):
        started.set()
        await closed.wait()
        settled.set()
        raise RuntimeError("page closed")

    documents = ChromiumDocuments(None, SimpleNamespace(policy=SimpleNamespace(timeout=20)))
    documents.empty_app_root = "root"
    page = documents.page = Mock(
        wait_for_function=wait_for_function, content=AsyncMock(), close=AsyncMock(side_effect=closed.set)
    )
    async with asyncio.timeout(2):
        read = asyncio.create_task(documents.content())
        await started.wait()
        read.cancel()
        with pytest.raises(asyncio.CancelledError):
            await read
        await documents.close_page()
    assert settled.is_set() and documents.dom_read is None
    page.content.assert_not_awaited()
