"""Offline regressions for overlapping access decisions and interrupted document reads."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from magic_scraper import access, browser_document, transport
from magic_scraper.browser_document import ChromiumDocuments
from magic_scraper.models import DiscoveryRequest
from magic_scraper.transport import Transport, classify

ORIGIN = "https://shop.test"
ITEM = ORIGIN + "/product"
INCIDENT = "Request unsuccessful. Incapsula incident ID: 123-456"


@pytest.mark.parametrize("delay", ["0", "2"])
def test_cooldown_does_not_replace_unresolved_challenge(monkeypatch, delay):
    now = 1_800_000_000
    monkeypatch.setattr(access, "time", SimpleNamespace(time=lambda: now))
    controller = access.AccessController()
    controller.observe(ORIGIN + "/a", "challenge")
    controller.observe(ORIGIN + "/b", "rate_limited", {"retry-after": delay})
    assert controller.gate(ITEM) == ("rate_limited" if delay == "2" else "challenge")
    now += 3
    assert controller.gate(ITEM) == "challenge"


async def test_local_pacing_does_not_create_a_server_cooldown():
    def fail(request):
        raise httpx.ReadError("connection closed")

    policy = DiscoveryRequest(url=ITEM, delay=2, timeout=0.1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as client:
        scraper = Transport(policy, client=client)
        scraper.dns["shop.test"] = True
        first = await scraper.get(ITEM)
        assert (first.state, first.error) == ("network_error", "ReadError")
        assert not scraper.network_retry_fits(ITEM)
        later = await scraper.get(ITEM + "/next")
        assert later.error == "RequestSpacingError"
        assert scraper.requests == 1 and not scraper.access_gate(ITEM)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ((429, 60), (503, 0)),
        ((429, 60), (503, 2)),
        ((503, 2), (429, 60)),
        ((503, 60), (429, 2)),
    ],
)
async def test_overlapping_responses_keep_longest_cooldown(monkeypatch, first, second):
    # Advance both request clocks without changing the event loop's timeout clock.
    now = 1_800_000_000
    clock = SimpleNamespace(time=lambda: now, monotonic=lambda: now)
    monkeypatch.setattr(access, "time", clock)
    monkeypatch.setattr(transport, "time", clock)
    both_started = asyncio.Barrier(2)
    release_second = asyncio.Event()
    calls = []

    async def respond(request):
        path = request.url.path
        calls.append(path)
        if path == "/product":
            return httpx.Response(200)
        await both_started.wait()
        if path == "/b":
            await release_second.wait()
        status, delay = first if path == "/a" else second
        return httpx.Response(status, headers={"Retry-After": str(delay)})

    policy = DiscoveryRequest(url=ITEM, delay=0, timeout=5)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as client:
        scraper = Transport(policy, client=client)
        scraper.dns["shop.test"] = True
        async with asyncio.timeout(2), asyncio.TaskGroup() as group:
            pending = group.create_task(scraper.request("GET", ORIGIN + "/b", retry_attempts=1))
            a = await scraper.request("GET", ORIGIN + "/a", retry_attempts=1)
            release_second.set()
            b = await pending
        assert (a.status_code, b.status_code) == (first[0], second[0])

        assert (await scraper.get(ITEM)).state == "rate_limited"
        async with asyncio.timeout(15) as deadline:
            scraper.collection_deadline = deadline
            assert not scraper.network_retry_fits(ITEM)

        scraper.collection_deadline = None

        now += 59
        assert scraper.access_gate(ITEM) == "rate_limited"
        assert (await scraper.get(ITEM, refresh=True)).state == "rate_limited"
        assert sorted(calls) == ["/a", "/b"]
        now += 2
        assert (await scraper.get(ITEM, refresh=True)).state == "accessible"
        assert calls.count("/product") == 1


@pytest.mark.parametrize(
    ("early", "remaining", "late"),
    [
        pytest.param("first", 100, True, id="late-second-chunk"),
        pytest.param("", 100, True, id="all-bytes-late"),
        pytest.param("first", 10, True, id="capped"),
        pytest.param("first", 100, False, id="eof-before-second-cancel"),
    ],
)
async def test_double_cancel_charges_chromium_bytes_once(monkeypatch, early, remaining, late):
    reading, release_read = asyncio.Event(), asyncio.Event()
    closing, release_close = asyncio.Event(), asyncio.Event()
    stream_closed = asyncio.Event()
    chunks = iter(filter(None, [early, "second"]))

    async def send(method, params):
        if method == "Fetch.takeResponseBodyAsStream":
            return {"stream": "body"}
        if method == "IO.read":
            chunk = next(chunks)
            if chunk == early:
                return {"data": chunk, "eof": False}
            reading.set()
            await release_read.wait()
            return {"data": chunk, "eof": True}
        if method == "IO.close":
            stream_closed.set()
            return
        assert method == "Fetch.enable"

    session = Mock(send=send)

    async def navigate(*args, **kwargs):
        session.on.call_args.args[1]({"requestId": "document", "responseStatusCode": 200})
        await release_close.wait()

    async def close_page():
        closing.set()
        await release_close.wait()

    page = Mock(goto=navigate, close=close_page)
    monkeypatch.setattr(browser_document, "new_page", AsyncMock(return_value=page))
    policy = DiscoveryRequest(url=ITEM, delay=0, timeout=5)
    scraper = Transport(policy, client=Mock())
    scraper.dns["shop.test"] = True
    scraper.bytes = initial = policy.max_total_bytes - remaining
    documents = ChromiumDocuments(None, scraper)
    documents.context = AsyncMock()
    documents.context.new_cdp_session.return_value = session

    async with asyncio.timeout(2):
        task = asyncio.create_task(scraper.request("GET", ITEM, document_client=documents, retry_attempts=1))
        try:
            await reading.wait()
            task.cancel()
            await closing.wait()
            if not late:
                release_read.set()
                await stream_closed.wait()
            task.cancel()
            await asyncio.wait({task})
            assert task.cancelled()
        finally:
            release_read.set()
            release_close.set()
            await asyncio.gather(task, return_exceptions=True)
            await documents.close()

    assert scraper.bytes == initial + min(remaining, len((early + "second").encode()))
    if scraper.bytes == policy.max_total_bytes:
        assert (await scraper.get(ITEM + "/next")).state == "budget_exhausted"


@pytest.mark.parametrize("tag", ["code", "pre"])
@pytest.mark.parametrize("inside", [True, False], ids=["inside-frame", "around-frame"])
def test_quoted_incident_is_not_a_denial(tag, inside):
    genuine = f"<iframe>{INCIDENT}</iframe>"
    if inside:
        quoted = f"<iframe><{tag}>{INCIDENT}</{tag}></iframe>"
    else:
        quoted = f"<{tag}>{genuine}</{tag}>"
    assert classify(200, quoted, "text/html") == "accessible"
    assert classify(200, quoted + genuine, "text/html") == "forbidden"
