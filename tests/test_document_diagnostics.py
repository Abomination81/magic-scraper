"""Offline Chromium document failures with the real transport and retry policy."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from magic_scraper import browser_document
from magic_scraper.browser_document import ChromiumDocuments
from magic_scraper.models import DiscoveryRequest
from magic_scraper.pages.fetch import fetch
from magic_scraper.transport import Transport

URL = "https://shop.test/product"


def failed_documents(monkeypatch, *attempts):
    transport = Transport(DiscoveryRequest(url=URL), client=Mock())
    transport.public_address = AsyncMock(return_value=True)
    documents = ChromiumDocuments(None, transport)
    session = Mock(send=AsyncMock())
    documents.context = Mock(new_cdp_session=AsyncMock(return_value=session))
    events = iter(attempts)

    async def goto(url, **kwargs):
        event, failure = next(events)
        request = SimpleNamespace(
            url=url, method="GET", frame=page.main_frame, resource_type="document", failure=None
        )
        route = Mock(request=request, continue_=AsyncMock())
        await documents._route(route)
        request.failure = failure
        if event:
            session.on.call_args.args[1](event)
        raise RuntimeError("private navigation details net::ERR_CONNECTION_RESET")

    page = Mock(goto=goto, close=AsyncMock())
    monkeypatch.setattr(browser_document, "new_page", AsyncMock(return_value=page))
    return documents


@pytest.mark.parametrize(
    ("reason", "failure", "expected", "error", "retryable"),
    [
        ("Failed", None, "Failed", "NetworkError", True),
        ("Failed", "net::ERR_HTTP2_PROTOCOL_ERROR", "net::ERR_HTTP2_PROTOCOL_ERROR", "NetworkError", True),
        ("Failed", "net::ERR_TIMED_OUT at https://private.test", "Failed", "NetworkError", True),
        ("Aborted", None, "Aborted", "NetworkError", False),
        ("ConnectionClosed", "net::ERR_ABORTED", "ConnectionClosed", "ReadError", True),
        ("TimedOut", None, "TimedOut", "DocumentTimeoutError", True),
        ("private detail", None, "Unknown", "NetworkError", False),
        (None, "net::ERR_PRIVATE", "NavigationEnded", "NetworkError", False),
        (None, "net::ERR_EMPTY_RESPONSE", "net::ERR_EMPTY_RESPONSE", "NetworkError", False),
    ],
)
async def test_pre_header_diagnostic_preserves_transport_contract(
    monkeypatch, reason, failure, expected, error, retryable
):
    event = {"responseErrorReason": reason} if reason else None
    documents = failed_documents(monkeypatch, (event, failure))
    result = await documents.transport.request("GET", URL, document_client=documents, retry_attempts=1)
    assert (result.state, result.status_code, result.error) == ("network_error", None, error)
    assert documents.failure_reason == expected
    assert documents.retryable_failure is retryable
    assert documents.requests == documents.transport.requests == 1
    assert documents.page is documents.navigation is documents._document_request is None


async def test_retry_keeps_original_counter_and_clears_pre_header_diagnostic(monkeypatch):
    documents = failed_documents(
        monkeypatch,
        ({"responseErrorReason": "Failed"}, "net::ERR_HTTP2_PROTOCOL_ERROR"),
        ({"responseErrorReason": "Failed", "responseStatusCode": 403}, "net::ERR_ABORTED"),
    )
    discovery = SimpleNamespace(transport=documents.transport, robots_allowed=AsyncMock(return_value=True))
    result = await fetch(discovery, URL, documents=documents)
    assert (result.state, result.status_code) == ("forbidden", 403)
    assert documents.requests == documents.transport.requests == 2
    assert documents.retried_errors == {"NetworkError": 1}
    assert documents.failure_reason is None and not documents.retryable_failure


async def test_response_deadline_does_not_reuse_network_reason(monkeypatch):
    documents = failed_documents(monkeypatch, ({"responseErrorReason": "Failed"}, None), (None, None))
    transport = documents.transport
    await transport.request("GET", URL, document_client=documents, retry_attempts=1)
    assert documents.failure_reason == "Failed"

    monkeypatch.setattr(browser_document.asyncio, "wait", AsyncMock(side_effect=TimeoutError))
    result = await transport.request("GET", URL, document_client=documents, retry_attempts=1)
    assert result.error == "DocumentResponseTimeoutError"
    assert documents.failure_reason is None and not documents.retryable_failure


@pytest.mark.parametrize(
    ("reason", "extra", "expected", "released"),
    [
        ("Failed", {}, "net::ERR_HTTP2_PROTOCOL_ERROR", True),
        ("Failed", {"responseHeaders": [{"name": "x", "value": "v"}]}, "Failed", False),
        ("Failed", {"responseStatusCode": 403}, None, False),
        ("Failed", {"responseStatusCode": 302}, None, False),
        ("BlockedByResponse", {}, "BlockedByResponse", False),
        ("AccessDenied", {}, "AccessDenied", False),
    ],
)
async def test_late_network_error_only_from_already_failed_request(
    monkeypatch, reason, extra, expected, released
):
    transport = Transport(DiscoveryRequest(url=URL), client=Mock())
    transport.public_address = AsyncMock(return_value=True)
    docs = ChromiumDocuments(None, transport)
    done = asyncio.Event()
    event = dict(requestId="current", responseErrorReason=reason, **extra)
    request = SimpleNamespace(url=URL, method="GET", resource_type="document", failure=None)

    async def send(method, params):
        if method == "Fetch.continueRequest":
            assert params == {"requestId": "current"}
            done.set()

    session = Mock(send=AsyncMock(side_effect=send))

    async def navigate(*a, **k):
        request.frame = page.main_frame
        await docs._route(Mock(request=request, continue_=AsyncMock()))
        session.on.call_args.args[1](event)
        await done.wait()
        request.failure = "net::ERR_HTTP2_PROTOCOL_ERROR"
        raise RuntimeError("private address")

    page = Mock(goto=navigate, close=AsyncMock(side_effect=done.set))
    docs.context = Mock(new_cdp_session=AsyncMock(return_value=session))
    monkeypatch.setattr(browser_document, "new_page", AsyncMock(return_value=page))
    out = await transport.request("GET", URL, document_client=docs, retry_attempts=1, follow_redirects=False)
    assert not out.body and docs.requests == transport.requests == 1 and not docs.committed
    assert [c.args[0] for c in session.send.await_args_list] == (
        ["Fetch.enable", "Fetch.continueRequest"] if released else ["Fetch.enable"]
    )
    assert docs.failure_reason == expected and docs.page is None
