"""Chromium failures stop before commit and release the outstanding CDP calls."""

import asyncio
import gc
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from magic_scraper import browser_document
from magic_scraper.browser_document import ChromiumBlockedError, ChromiumDocuments, DocumentTimeoutError
from magic_scraper.browser_runtime import BrowserRuntime
from magic_scraper.models import DiscoveryRequest
from magic_scraper.transport import Transport


@pytest.mark.parametrize("stage", ["context", "page"])
async def test_cancelled_setup_releases_late_browser_objects(monkeypatch, stage):
    started, release = asyncio.Event(), asyncio.Event()
    page = SimpleNamespace(close=AsyncMock(), goto=AsyncMock())
    context = SimpleNamespace(
        route=AsyncMock(),
        new_cdp_session=AsyncMock(),
        close=AsyncMock(),
        _magic_workers=Mock(close=AsyncMock()),
    )

    async def create(*args, **kwargs):
        started.set()
        await release.wait()
        return context if stage == "context" else page

    transport = Mock(client=Mock(headers={"user-agent": "test"}), browser_context=create)
    documents = ChromiumDocuments(Mock(), transport)
    if stage == "page":
        documents.context = context
    monkeypatch.setattr(
        browser_document, "new_page", create if stage == "page" else AsyncMock(return_value=page)
    )

    async def request():
        async with documents.stream("GET", "http://127.0.0.1/", headers={}, follow_redirects=False):
            pytest.fail("Cancelled setup must not deliver a response")

    async with asyncio.timeout(2):
        task = asyncio.create_task(request())
        await started.wait()
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        if stage == "page":
            page.close.assert_awaited_once()
        assert documents.page is None
        await documents.close()
    page.goto.assert_not_awaited()
    context.close.assert_awaited_once()
    context._magic_workers.close.assert_awaited_once()


async def test_failed_fetch_setup_leaves_no_response_listener(monkeypatch):
    documents, _, _, closed = paused_document(monkeypatch, 200, {})
    session = documents.context.new_cdp_session.return_value
    session.send.side_effect = RuntimeError("session disconnected")
    transport = documents.transport
    result = await transport.request("GET", transport.policy.url, document_client=documents, retry_attempts=1)
    assert result.state == "network_error" and closed.is_set()
    assert session.on.call_args_list == session.remove_listener.call_args_list


async def test_stalled_page_setup_discards_incomplete_context(monkeypatch):
    monkeypatch.setattr(browser_document, "_CLOSE_TIMEOUT", 0.03)
    url = "http://127.0.0.1/"
    transport = Transport(DiscoveryRequest(url=url, allow_private=True, timeout=0.1), client=Mock())
    documents = ChromiumDocuments(None, transport)
    context = documents.context = SimpleNamespace(close=AsyncMock(), _magic_workers=Mock(close=AsyncMock()))

    async def stalled_page(context):
        # Chromium has opened a tab, but the page initializer never returns it.
        await asyncio.Event().wait()

    monkeypatch.setattr(browser_document, "new_page", stalled_page)
    async with asyncio.timeout(1):
        result = await transport.request("GET", url, document_client=documents, retry_attempts=1)
    assert result.state == "network_error" and result.error == "DocumentSetupTimeoutError"
    assert documents.context is documents.page is None and documents.requests == 0
    context.close.assert_awaited_once()
    context._magic_workers.close.assert_awaited_once()


@pytest.mark.parametrize(
    ("reason", "error"),
    [
        ("ConnectionReset", httpx.ReadError),
        ("NameNotResolved", httpx.ConnectError),
        ("TimedOut", DocumentTimeoutError),
        ("BlockedByResponse", ChromiumBlockedError),
        ("untrusted detail", httpx.NetworkError),
    ],
)
async def test_paused_failure_has_safe_category_and_closes_navigation(monkeypatch, reason, error):
    session = Mock(send=AsyncMock())
    stopped = asyncio.Event()

    async def navigate(*args, **kwargs):
        session.on.call_args.args[1]({"responseErrorReason": reason})
        await stopped.wait()

    page = Mock(goto=navigate, close=AsyncMock(side_effect=stopped.set))
    monkeypatch.setattr(browser_document, "new_page", AsyncMock(return_value=page))
    documents = ChromiumDocuments(None, None)
    documents.context = Mock(new_cdp_session=AsyncMock(return_value=session))

    async with asyncio.timeout(2):
        with pytest.raises(error) as raised:
            async with documents.stream("GET", "http://127.0.0.1/", headers={}, follow_redirects=False):
                pytest.fail("Response should not be admitted")
    assert reason not in str(raised.value)
    assert stopped.is_set() and documents.navigation is None and documents.pending is None
    assert [call.args[0] for call in session.send.await_args_list] == ["Fetch.enable"]


def paused_document(monkeypatch, status, headers, *, stall=False):
    url = "http://127.0.0.1/product"
    transport = Transport(DiscoveryRequest(url=url, allow_private=True, timeout=0.2), client=Mock())
    documents = ChromiumDocuments(None, transport)
    reading, closed = asyncio.Event(), asyncio.Event()
    event = {
        "requestId": "document",
        "responseStatusCode": status,
        "responseHeaders": [{"name": k, "value": v} for k, v in headers.items()],
    }

    async def send(method, params):
        if method == "Fetch.takeResponseBodyAsStream":
            return {"stream": "body"}
        if method == "IO.read":
            if not reading.is_set():
                reading.set()
                return {"data": "partial", "eof": False}
            if stall:
                await closed.wait()
            raise RuntimeError("private browser error")
        assert method in ("Fetch.enable", "IO.close")

    session = Mock(send=AsyncMock(side_effect=send))

    async def navigate(*args, **kwargs):
        session.on.call_args.args[1](event)
        await closed.wait()

    page = Mock(goto=navigate, close=AsyncMock(side_effect=closed.set))
    monkeypatch.setattr(browser_document, "new_page", AsyncMock(return_value=page))
    documents.context = Mock(new_cdp_session=AsyncMock(return_value=session))
    return documents, event, reading, closed


@pytest.mark.parametrize(("status", "state"), [(200, "network_error"), (429, "rate_limited")])
async def test_deadline_after_headers_does_not_restart_navigation(monkeypatch, status, state):
    documents, event, reading, closed = paused_document(
        monkeypatch, status, {"Retry-After": "15", "Set-Cookie": "private"}
    )
    session = documents.context.new_cdp_session.return_value

    async def deadline(*args, **kwargs):
        # Deliver headers just before the task waiting for them times out.
        session.on.call_args.args[1](event)
        raise TimeoutError

    monkeypatch.setattr(browser_document.asyncio, "wait", deadline)
    transport = documents.transport
    url = transport.policy.url
    result = await transport.request("GET", url, document_client=documents, retry_attempts=1)
    assert result.error == "DocumentBodyTimeoutError"
    assert result.state == state
    assert documents.failed_body_response == (status, {"retry-after": "15"})
    assert not reading.is_set() and closed.is_set() and documents.pending is None


@pytest.mark.parametrize("stall", [False, True])
@pytest.mark.parametrize(
    ("status", "headers", "state"),
    [
        (401, {}, "authentication_required"),
        (403, {}, "forbidden"),
        (403, {"CF-Mitigated": "challenge"}, "challenge"),
        (200, {"CF-Mitigated": "challenge"}, "challenge"),
        (429, {"Retry-After": "120"}, "rate_limited"),
        (429, {}, "rate_limited"),
    ],
)
async def test_failed_document_body_retains_access_policy(monkeypatch, stall, status, headers, state):
    documents, _, _, closed = paused_document(
        monkeypatch, status, {**headers, "Set-Cookie": "private", "X-Secret": "private"}, stall=stall
    )
    transport = documents.transport
    url = transport.policy.url
    before = time.time()
    result = await transport.request("GET", url, document_client=documents, retry_attempts=2)
    assert result.status_code == status and result.state == state
    assert result.error == ("DocumentBodyTimeoutError" if stall else "ReadError")
    assert result.headers == {k.lower(): v for k, v in headers.items()}
    assert not result.body and not result.body_bytes and not result.size
    assert transport.requests == 1 and documents.committed == 0
    assert transport.failures["127.0.0.1"] == 0
    assert closed.is_set() and documents.pending is documents.navigation is documents.body_read is None
    assert transport.access.gate(url) == state
    if "Retry-After" in headers:
        assert transport.access.states["http://127.0.0.1"]["retry_at"] >= before + 120
    assert (await transport.request("GET", url, document_client=documents)).state == state
    assert transport.requests == 1


async def test_document_body_cancellation_propagates_without_reusing_denial(monkeypatch):
    documents, event, reading, closed = paused_document(monkeypatch, 403, {}, stall=True)
    transport = documents.transport

    async def request():
        return await transport.request(
            "GET", transport.policy.url, document_client=documents, retry_attempts=1
        )

    async with asyncio.timeout(2):
        task = asyncio.create_task(request())
        await reading.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert closed.is_set() and documents.pending is documents.navigation is documents.body_read is None
    event.clear()
    event["responseErrorReason"] = "ConnectionReset"
    result = await request()
    assert result.status_code is None and result.state == "network_error" and result.error == "ReadError"


@pytest.mark.parametrize("stall", [False, True])
async def test_failed_success_body_is_still_a_network_error(monkeypatch, stall):
    documents, _, _, _ = paused_document(monkeypatch, 200, {}, stall=stall)
    transport = documents.transport
    result = await transport.request("GET", transport.policy.url, document_client=documents, retry_attempts=1)
    assert result.state == "network_error" and result.status_code is None and not result.body
    assert result.error == ("DocumentBodyTimeoutError" if stall else "ReadError")
    assert not transport.access.events and documents.committed == 0


async def test_document_stops_reading_when_another_request_spends_the_budget(monkeypatch):
    documents, _, _, _ = paused_document(monkeypatch, 200, {"Content-Type": "text/html"})
    transport = documents.transport
    transport.bytes = transport.policy.max_total_bytes - 10
    session = documents.context.new_cdp_session.return_value
    send = session.send.side_effect

    async def concurrent_read(method, params):
        part = await send(method, params)
        if method == "IO.read":
            transport.bytes += 5
        return part

    session.send.side_effect = concurrent_read
    try:
        result = await transport.request(
            "GET", transport.policy.url, document_client=documents, retry_attempts=1
        )
        assert result.state == "truncated" and result.body == "parti" and result.size == 5
        assert transport.bytes == transport.policy.max_total_bytes
        assert [call.args[0] for call in session.send.await_args_list][-2:] == ["IO.read", "IO.close"]
    finally:
        await documents.close_page()


@pytest.fixture
async def loopback():
    hits = []

    async def serve(reader, writer):
        try:
            request = await reader.readuntil(b"\r\n\r\n")
            path = request.split()[1].decode()
            hits.append(path)
            if path == "/empty":
                return
            if path == "/chunked":
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nTransfer-Encoding: chunked\r\n\r\n"
                    b"4\r\ntest\r\n0\r\n\r\n"
                )
                await writer.drain()
            elif path != "/headers":
                status = b"403 Forbidden" if path == "/denied" else b"200 OK"
                length = b"100000" if path in ("/body", "/short", "/identity") else b"4"
                encoding = b"Content-Encoding: identity\r\n" if path == "/identity" else b""
                writer.write(
                    b"HTTP/1.1 "
                    + status
                    + b"\r\nContent-Type: text/html\r\n"
                    + encoding
                    + b"Content-Length: "
                    + length
                    + b"\r\n\r\ntest"
                )
                await writer.drain()
            if path in ("/headers", "/body"):
                await reader.read()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}", hits


async def test_loopback_errors_timeouts_and_single_denial(loopback):
    api = pytest.importorskip("playwright.async_api")
    async with api.async_playwright() as pw:
        if not Path(pw.chromium.executable_path).is_file():
            pytest.skip("Chromium not installed")
    origin, hits = loopback
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    unhandled = []
    loop.set_exception_handler(lambda _, context: unhandled.append(context))
    try:
        async with asyncio.timeout(12), BrowserRuntime("chromium") as runtime:
            for path, expected in (
                ("/empty", "NetworkError"),
                ("/short", "RemoteProtocolError"),
                ("/identity", "RemoteProtocolError"),
                ("/chunked", "accessible"),
                ("/headers", "DocumentResponseTimeoutError"),
                ("/body", "DocumentBodyTimeoutError"),
                ("/denied", "forbidden"),
            ):
                url = origin + path
                transport = Transport(DiscoveryRequest(url=url, allow_private=True, timeout=1))
                documents = ChromiumDocuments(runtime, transport)
                try:
                    result = await transport.request(
                        "GET", url, document_client=documents, retry_attempts=1, follow_redirects=False
                    )
                    assert documents.requests == transport.requests == 1 and documents.committed == 0
                    if path == "/chunked":
                        assert result.state == expected and result.body == "test"
                        assert documents.length_checks == {"unverified_no_length": 1}
                    elif path == "/denied":
                        assert result.state == expected and result.status_code == 403
                    else:
                        assert result.state == "network_error" and result.status_code is None
                        assert not result.body and not documents.context.pages
                        assert result.error == expected
                        if path == "/empty":
                            assert documents.failure_reason == "net::ERR_EMPTY_RESPONSE"
                        if path in ("/short", "/identity"):
                            assert documents.length_checks == {"mismatched": 1}
                finally:
                    await documents.close()
                    await transport.close()
            assert hits == ["/empty", "/short", "/identity", "/chunked", "/headers", "/body", "/denied"]
        gc.collect()
        await asyncio.sleep(0)
        assert not unhandled
    finally:
        loop.set_exception_handler(previous)


@pytest.mark.parametrize("close", [ChromiumDocuments.close, ChromiumDocuments.close_page])
async def test_unresponsive_page_discards_context_before_reuse(monkeypatch, close):
    monkeypatch.setattr(browser_document, "_CLOSE_TIMEOUT", 0.03)
    documents = ChromiumDocuments(None, None)
    documents.page = SimpleNamespace(close=asyncio.Event().wait)
    workers = SimpleNamespace(close=AsyncMock(side_effect=asyncio.Event().wait))
    documents.context = SimpleNamespace(close=asyncio.Event().wait, _magic_workers=workers)
    navigation = documents.navigation = asyncio.create_task(asyncio.Event().wait())
    async with asyncio.timeout(1):
        await close(documents)
    assert navigation.cancelled()
    workers.close.assert_awaited_once()
    assert documents.navigation is None and documents.page is None and documents.context is None
