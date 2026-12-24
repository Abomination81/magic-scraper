"""Offline failures and deadline races with an admitted GET still pending at page close."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from magic_scraper import browser_document
from magic_scraper.browser_document import ChromiumDocuments
from magic_scraper.models import DiscoveryRequest
from magic_scraper.pages.fetch import fetch
from magic_scraper.transport import Transport

URL = "https://shop.test/product"


def pending_documents(monkeypatch, *requests, event=None):
    transport = Transport(DiscoveryRequest(url=URL, timeout=0.25), client=Mock())
    transport.public_address = AsyncMock(return_value=True)
    documents = ChromiumDocuments(None, transport)
    session = Mock(send=AsyncMock())
    documents.context = Mock(new_cdp_session=AsyncMock(return_value=session))
    admitted = asyncio.Event()
    attempts = iter(requests)

    async def new_page(context):
        request = next(attempts)
        closed = asyncio.Event()

        async def navigate(url, **kwargs):
            request.url, request.frame = url, page.main_frame
            request.method, request.resource_type = "GET", "document"
            await documents._route(Mock(request=request, continue_=AsyncMock()))
            admitted.set()
            if event is not None:
                session.on.call_args.args[1](event)
                return
            await closed.wait()

        async def close():
            request.failure = "net::ERR_ABORTED"
            closed.set()

        page = Mock(goto=navigate, close=close)
        return page

    monkeypatch.setattr(browser_document, "new_page", new_page)
    discovery = SimpleNamespace(transport=transport, robots_allowed=AsyncMock(return_value=True))
    return discovery, documents, admitted


async def failed_fetch(monkeypatch, request, reason="Failed"):
    event = {"requestId": "main", "responseErrorReason": reason}
    discovery, documents, _ = pending_documents(monkeypatch, request, event=event)
    documents.context.cookies = AsyncMock(return_value=[])
    trace = []
    reply = Mock(return_value=httpx.Response(200, content=b"recovered"))
    monkeypatch.setattr(
        "magic_scraper.browser_recovery.document_client",
        lambda timeout: httpx.AsyncClient(transport=httpx.MockTransport(reply), timeout=timeout),
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: pytest.fail("unexpected shared request"))
    ) as client:
        documents.transport.client = client
        documents.transport.owns_client = True
        result = await fetch(discovery, URL, documents=documents, trace=trace)
    assert request.failure == "net::ERR_ABORTED"
    assert documents.page is documents.navigation is documents._document_request is None
    assert documents.http_requests == reply.call_count
    return result, documents, trace


@pytest.mark.parametrize(
    ("status", "headers", "state"),
    [
        (403, {}, "forbidden"),
        (429, {"Retry-After": "120"}, "rate_limited"),
        (200, {}, "network_error"),
        (200, {"CF-Mitigated": "challenge"}, "challenge"),
    ],
)
@pytest.mark.parametrize("reason", ["Failed", "ConnectionReset"])
async def test_failed_event_preserves_existing_response(monkeypatch, reason, status, headers, state):
    request = SimpleNamespace(
        failure="net::ERR_HTTP2_PROTOCOL_ERROR",
        existing_response=SimpleNamespace(status=status, headers={**headers, "Set-Cookie": "private"}),
    )
    result, documents, trace = await failed_fetch(monkeypatch, request, reason)
    assert (result.state, result.incomplete_status_code) == (state, status)
    assert documents.failed_body_response == (status, {k.lower(): v for k, v in headers.items()})
    assert trace[0]["body_incomplete"] and trace[0]["status_code"] == status
    assert "browser_reason" not in trace[0] and documents.failure_reason is None
    assert documents.requests == documents.transport.requests == len(trace) == 1
    assert not documents.retryable_failure and not documents.retried_errors and not documents.http_requests
    if state != "network_error":
        assert documents.transport.access.gate(URL) == state


@pytest.mark.parametrize(
    ("failure", "block"),
    [
        ("net::ERR_BLOCKED_BY_CLIENT", "BlockedByClient"),
        ("net::ERR_BLOCKED_BY_RESPONSE", "BlockedByResponse"),
        ("net::ERR_ACCESS_DENIED", "AccessDenied"),
        ("net::ERR_NETWORK_ACCESS_DENIED", "AccessDenied"),
    ],
)
async def test_failed_event_preserves_explicit_block(monkeypatch, failure, block):
    result, documents, trace = await failed_fetch(monkeypatch, SimpleNamespace(failure=failure))
    assert (result.state, result.error) == ("network_error", "ChromiumBlockedError")
    assert trace[0]["browser_reason"] == block
    assert documents.requests == documents.transport.requests == len(trace) == 1
    assert not documents.retryable_failure and not documents.retried_errors and not documents.http_requests


async def test_failed_event_allows_pre_header_protocol_recovery(monkeypatch):
    request = SimpleNamespace(failure="net::ERR_HTTP2_PROTOCOL_ERROR", existing_response=None)
    result, documents, trace = await failed_fetch(monkeypatch, request)
    assert trace[0]["browser_reason"] == "net::ERR_HTTP2_PROTOCOL_ERROR"
    assert (result.state, result.engine, result.body) == ("accessible", "httpx", "recovered")
    assert documents.requests == documents.transport.requests == len(trace) == 2
    assert documents.http_requests == 1 and documents.retried_errors == {"NetworkError": 1}


async def test_deadline_records_only_pre_close_failure_and_resets_on_retry(monkeypatch):
    first = SimpleNamespace(failure="net::ERR_CONNECTION_RESET")
    second = SimpleNamespace(failure=None)
    discovery, documents, _ = pending_documents(monkeypatch, first, second)
    trace = []
    result = await fetch(discovery, URL, documents=documents, trace=trace)
    assert result.error == "DocumentResponseTimeoutError"
    assert [hop["error"] for hop in trace] == [result.error, result.error]
    assert trace[0]["browser_reason"] == "net::ERR_CONNECTION_RESET"
    assert "browser_reason" not in trace[1]
    assert first.failure == second.failure == "net::ERR_ABORTED"
    assert documents.requests == documents.transport.requests == 2
    assert documents.retried_errors == {result.error: 1}
    assert documents.failure_reason is None
    assert documents.page is documents.navigation is documents._document_request is None


@pytest.mark.parametrize("failure", ["net::ERR_UNKNOWN", "net::ERR_CONNECTION_RESET at https://private.test"])
async def test_deadline_ignores_unlisted_or_partial_failure_codes(monkeypatch, failure):
    _, documents, _ = pending_documents(monkeypatch, SimpleNamespace(failure=failure))
    result = await documents.transport.request("GET", URL, document_client=documents, retry_attempts=1)
    assert result.error == "DocumentResponseTimeoutError"
    assert documents.failure_reason is None


@pytest.mark.parametrize(
    ("failure", "status", "state"),
    [
        ("net::ERR_BLOCKED_BY_CLIENT", None, "network_error"),
        ("net::ERR_BLOCKED_BY_RESPONSE", None, "network_error"),
        ("net::ERR_ACCESS_DENIED", None, "network_error"),
        ("net::ERR_NETWORK_ACCESS_DENIED", None, "network_error"),
        ("net::ERR_CONNECTION_RESET", 200, "network_error"),
        ("net::ERR_CONNECTION_RESET", 403, "forbidden"),
        ("net::ERR_CONNECTION_RESET", 429, "rate_limited"),
    ],
)
async def test_deadline_cannot_retry_observed_response_or_block(monkeypatch, failure, status, state):
    request = SimpleNamespace(failure=failure)
    error = "ChromiumBlockedError"
    if status:
        error = "DocumentBodyTimeoutError"
        request.existing_response = SimpleNamespace(
            status=status, headers={"Set-Cookie": "private", "Retry-After": "10"}
        )
    discovery, documents, _ = pending_documents(monkeypatch, request)
    trace = []
    result = await fetch(discovery, URL, documents=documents, trace=trace)
    assert (result.error, result.state, result.incomplete_status_code) == (error, state, status)
    assert documents.transport.requests == documents.requests == len(trace) == 1
    assert not documents.retried_errors and not documents.retryable_failure
    if status:
        assert documents.failed_body_response == (status, {"retry-after": "10"})
        assert "browser_reason" not in trace[0]


class DetachedRequest:
    @property
    def existing_response(self):
        raise RuntimeError("browser disconnected")


@pytest.mark.parametrize(
    ("failure", "error", "reason"),
    [
        ("net::ERR_BLOCKED_BY_RESPONSE", "ChromiumBlockedError", "BlockedByResponse"),
        ("net::ERR_HTTP2_PROTOCOL_ERROR", "DocumentDetachedTimeoutError", None),
        (None, "DocumentDetachedTimeoutError", None),
    ],
)
async def test_detached_deadline_stops_after_one_get(monkeypatch, failure, error, reason):
    request = DetachedRequest()
    request.failure = failure
    discovery, documents, _ = pending_documents(monkeypatch, request, SimpleNamespace(failure=None))
    trace = []
    result = await fetch(discovery, URL, documents=documents, trace=trace)
    assert documents.requests == documents.transport.requests == len(trace) == 1
    assert (result.state, result.error, documents.timeout_error) == ("network_error", error, error)
    assert trace[0].get("browser_reason") == reason
    assert not documents.retryable_failure and not documents.retried_errors and not documents.http_requests
    assert request.failure == "net::ERR_ABORTED"
    assert documents.page is documents.navigation is documents._document_request is None


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        ("net::ERR_HTTP2_PROTOCOL_ERROR", "NetworkError"),
        ("net::ERR_BLOCKED_BY_RESPONSE", "ChromiumBlockedError"),
    ],
)
async def test_unreadable_response_cannot_establish_pre_header_failure(monkeypatch, failure, error):
    request = DetachedRequest()
    request.failure = failure
    result, documents, trace = await failed_fetch(monkeypatch, request)
    assert result.error == error
    assert documents.requests == documents.transport.requests == len(trace) == 1
    assert not documents.retryable_failure and not documents.http_requests


@pytest.mark.parametrize("status", [None, 403])
async def test_deadline_with_unreadable_failure_preserves_response(monkeypatch, status):
    class DetachedFailure:
        def __getattr__(self, name):
            if name == "failure":
                raise RuntimeError("browser disconnected")
            raise AttributeError(name)

    request = DetachedFailure()
    request.existing_response = SimpleNamespace(status=status, headers={}) if status else None
    discovery, documents, _ = pending_documents(monkeypatch, request)
    trace = []
    result = await fetch(discovery, URL, documents=documents, trace=trace)
    assert documents.requests == documents.transport.requests == len(trace) == 1
    assert not documents.retryable_failure and not documents.retried_errors and not documents.http_requests
    if status:
        assert (result.state, result.incomplete_status_code) == ("forbidden", status)
        assert documents.transport.access.gate(URL) == "forbidden"
    else:
        assert result.error == "DocumentDetachedTimeoutError"


async def test_external_cancellation_still_closes_and_propagates(monkeypatch):
    request = DetachedRequest()
    discovery, documents, admitted = pending_documents(monkeypatch, request)
    async with asyncio.timeout(2):
        task = asyncio.create_task(fetch(discovery, URL, documents=documents))
        await admitted.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert request.failure == "net::ERR_ABORTED"
    assert documents.requests == 1
    assert documents.page is documents.navigation is documents._document_request is None
