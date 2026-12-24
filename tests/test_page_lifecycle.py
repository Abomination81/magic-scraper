"""Page reads must release every owned resource, including on cancellation."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from magic_scraper import page_scrape
from magic_scraper.browser_document import ChromiumDocuments
from magic_scraper.models import DiscoveryRequest
from magic_scraper.transport import Transport


@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_cancelled_read_releases_documents_browser_and_transport(monkeypatch, cleanup_fails):
    events = []
    started = asyncio.Event()

    @asynccontextmanager
    async def browser(mode):
        try:
            yield SimpleNamespace(selected=mode)
        finally:
            events.append("browser")

    async def resolve(url):
        started.set()
        await asyncio.Future()

    async def close_documents(self):
        events.append("documents")
        if cleanup_fails:
            raise OSError("document cleanup failed")

    async def close_transport():
        events.append("transport")

    monkeypatch.setattr(page_scrape, "BrowserRuntime", browser)
    monkeypatch.setattr(ChromiumDocuments, "close", close_documents)
    transport = Mock(spec=Transport)
    transport.in_scope.return_value = True
    transport.public_address = resolve
    transport.close = close_transport
    request = DiscoveryRequest(url="https://example.test/items", max_pages=1, browser="chromium")
    task = asyncio.create_task(page_scrape.scrape_pages(request, force_render=True, transport=transport))
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
    finally:
        task.cancel()
        with pytest.raises(OSError if cleanup_fails else asyncio.CancelledError):
            await task
    assert events == ["documents", "browser", "transport"]


async def test_transport_closes_if_cache_setup_fails():
    request = DiscoveryRequest(url="https://example.test/items", max_pages=1)
    transport = Mock(spec=Transport)
    transport.enable_revalidation.side_effect = OSError("cache unavailable")
    transport.close = AsyncMock()
    with pytest.raises(OSError, match="cache unavailable"):
        await page_scrape.scrape_pages(request, revalidate=True, transport=transport)
    transport.close.assert_awaited_once_with()
