"""A redirect response belongs to the URL that returned it."""

import time
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import httpx
import pytest

from magic_scraper.models import DiscoveryRequest
from magic_scraper.transport import Transport

SOURCE = "https://shop.test/start"
REQUESTED = SOURCE + "#view"
TARGET = "https://destination.test/item"


@asynccontextmanager
async def mock_transport(responses, **options):
    calls = []

    def respond(request):
        url = str(request.url)
        calls.append(url)
        return responses[url]

    policy = DiscoveryRequest(url=REQUESTED, delay=0, **options)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        transport = Transport(policy, client=client)
        transport.public_address = AsyncMock(return_value=True)
        yield transport, calls


def assert_unsent(obs, target, state, redirects):
    assert obs.requested_url == REQUESTED
    assert obs.url == target and obs.redirects == redirects
    assert obs.state == state and obs.error
    assert obs.status_code is obs.incomplete_status_code is None
    assert not obs.headers and not obs.request_header_pairs and not obs.response_header_pairs
    assert not obs.body and not obs.body_bytes and not obs.content_hash
    assert obs.size == 0 and not obs.truncated


@pytest.mark.parametrize(
    ("state", "limits"),
    [
        ("out_of_scope", {}),
        ("forbidden", {}),
        ("circuit_open", {}),
        pytest.param("budget_exhausted", {"max_requests": 1}, id="request-budget"),
        pytest.param("budget_exhausted", {"max_total_bytes": 1024}, id="byte-budget"),
        ("network_error", {}),
        ("rate_limited", {}),
    ],
)
async def test_rejected_target_has_no_source_response(state, limits):
    responses = {SOURCE: httpx.Response(302, headers={"Location": TARGET}, text="source" * 200)}
    allowed = [] if state == "out_of_scope" else ["destination.test"]
    async with mock_transport(responses, allowed_hosts=allowed, max_response_bytes=1024, **limits) as (
        t,
        calls,
    ):
        if state == "forbidden":
            t.access.observe(TARGET, state)
        elif state == "circuit_open":
            t.failures["destination.test"] = 3
        elif state in ("network_error", "rate_limited"):
            deadline = time.monotonic() + 120
            t.next_request["destination.test"] = deadline
            if state == "network_error":
                t._network_backoff["destination.test"] = deadline

        obs = await t.request("GET", REQUESTED, retain_bytes=True)
        assert calls == [SOURCE] and t.requests == 1 and t.bytes == 1024
        assert_unsent(obs, TARGET, state, [SOURCE])
        if state == "network_error":
            assert obs.error == "NetworkBackoffError"
        if state == "forbidden":
            assert t.access.gate(TARGET) == state
            assert not t.access.gate(SOURCE)


async def test_redirect_loop_reports_repeated_target_without_resending():
    responses = {
        SOURCE: httpx.Response(307, headers={"Location": TARGET}, text="first"),
        TARGET: httpx.Response(302, headers={"Location": SOURCE}, text="second"),
    }
    async with mock_transport(responses, allowed_hosts=["destination.test"]) as (t, calls):
        obs = await t.request("GET", REQUESTED, retain_bytes=True)
        assert calls == [SOURCE, TARGET] and t.requests == 2
        assert_unsent(obs, SOURCE, "redirect_loop", [SOURCE, TARGET])


@pytest.mark.parametrize(
    ("status", "state"), [(200, "accessible"), (429, "rate_limited"), (503, "server_error")]
)
async def test_redirect_keeps_actual_target_response(status, state):
    responses = {
        SOURCE: httpx.Response(301, headers={"Location": TARGET}, text="source"),
        TARGET: httpx.Response(status, headers={"Retry-After": "120"}, text="destination"),
    }
    async with mock_transport(responses, allowed_hosts=["destination.test"]) as (t, calls):
        obs = await t.request("GET", REQUESTED, retain_bytes=True)
        assert calls == [SOURCE, TARGET]
        assert obs.requested_url == REQUESTED and obs.url == TARGET and obs.redirects == [SOURCE]
        assert (obs.state, obs.status_code) == (state, status)
        assert obs.body == "destination" and obs.body_bytes == b"destination"
        assert obs.headers["retry-after"] == "120" and "location" not in obs.headers
        assert not t.access.gate(SOURCE)
        if status in (429, 503):
            assert t.access.gate(TARGET) == "rate_limited"


@pytest.mark.parametrize(
    ("location", "follow", "state"),
    [(TARGET, False, "accessible"), ("ftp://destination.test/item", True, "invalid_redirect")],
)
async def test_unfollowed_redirect_retains_source_response(location, follow, state):
    responses = {SOURCE: httpx.Response(302, headers={"Location": location}, text="source")}
    async with mock_transport(responses) as (t, calls):
        obs = await t.request("GET", REQUESTED, follow_redirects=follow, retain_bytes=True)
        assert calls == [SOURCE]
        assert obs.requested_url == REQUESTED and obs.url == SOURCE
        assert obs.redirects == ([SOURCE] if follow else [])
        assert (obs.state, obs.status_code) == (state, 302)
        assert obs.headers["location"] == location and obs.body_bytes == b"source"
