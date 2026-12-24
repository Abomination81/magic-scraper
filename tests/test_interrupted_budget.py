"""Offline shared byte accounting for interrupted HTTPX document reads."""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from magic_scraper.browser_document import ChromiumDocuments
from magic_scraper.models import DiscoveryRequest
from magic_scraper.transport import Transport
from magic_scraper.urls import origin

URL = "https://shop.test/item"


class PartialBody(httpx.AsyncByteStream):
    def __init__(self):
        self.read = asyncio.Event()
        self.resume = asyncio.Event()

    async def __aiter__(self):
        yield b"a" * 512
        yield b"b" * 512
        self.read.set()
        await self.resume.wait()
        raise httpx.ReadError("interrupted")


@asynccontextmanager
async def fallback(stream, *, total=1536):
    def respond(request):
        if str(request.url) == URL:
            return httpx.Response(200, stream=stream)
        return httpx.Response(200, content=b"x" * 768)

    policy = DiscoveryRequest(
        url=URL, browser="chromium", delay=0, max_response_bytes=1024, max_total_bytes=total
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as client:
        transport = Transport(policy, client=client)
        transport.dns["shop.test"] = True
        documents = ChromiumDocuments(None, transport)
        documents.context = AsyncMock()
        documents.context.cookies.return_value = []
        documents.http_origin = origin(URL)
        with patch(
            "magic_scraper.browser_recovery.document_client",
            side_effect=lambda timeout: httpx.AsyncClient(
                transport=httpx.MockTransport(respond), timeout=timeout
            ),
        ):
            yield transport, documents


async def test_interrupted_fallback_spends_received_bytes():
    stream = PartialBody()
    stream.resume.set()
    async with fallback(stream, total=1024) as (transport, documents):
        obs = await transport.request(
            "GET", URL, document_client=documents, retry_attempts=1, retain_bytes=True
        )
        assert (obs.state, obs.error, obs.incomplete_status_code) == ("network_error", "ReadError", 200)
        assert not obs.body and not obs.body_bytes and not obs.size
        assert transport.stats()["response_bytes"] == 1024
        assert (await transport.get(URL + "/next")).state == "budget_exhausted"
        assert transport.requests == documents.http_requests == 1


@pytest.mark.parametrize("concurrent", [False, True])
async def test_cancellation_respects_shared_remaining_bytes(concurrent):
    stream = PartialBody()
    async with fallback(stream) as (transport, documents):
        task = asyncio.create_task(transport.request("GET", URL, document_client=documents, retry_attempts=1))
        try:
            await asyncio.wait_for(stream.read.wait(), timeout=2)
            if concurrent:
                other = await transport.get(URL + "/other")
                assert (other.state, other.size) == ("accessible", 768)
                assert transport.bytes == 768
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        if not concurrent:
            assert transport.bytes == 1024
            other = await transport.get(URL + "/other")
            assert (other.state, other.size) == ("truncated", 512)
        assert transport.bytes == 1536
        assert (await transport.get(URL + "/next")).state == "budget_exhausted"
        assert transport.requests == 2


async def test_close_failure_after_truncation_does_not_charge_twice():
    class BrokenClose(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"x" * 2048

        async def aclose(self):
            raise httpx.ReadError("close failed")

    async with fallback(BrokenClose(), total=4096) as (transport, documents):
        obs = await transport.request("GET", URL, document_client=documents, retry_attempts=1)
        assert obs.error == "ReadError" and obs.incomplete_status_code == 200
        assert transport.bytes == 1024
