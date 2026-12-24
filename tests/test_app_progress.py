"""Simulate browser delivery events and elapsed time without a network or real sleeps."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from magic_scraper.browser_document import ChromiumDocuments

BrowserTimeout = pytest.importorskip("playwright.async_api").TimeoutError
URL = "https://shop.test/item"


async def mounted(monkeypatch, *, timeout=30, deadline=48, root="__nuxt", state="accessible"):
    loop = asyncio.get_running_loop()
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(loop, "time", clock)
    handlers = {}
    docs = ChromiumDocuments(None, SimpleNamespace(policy=SimpleNamespace(timeout=timeout)))
    docs.empty_app_root = root
    docs.render_deadline = clock() + deadline
    docs.pending = {"requestId": "main"}
    docs.session = Mock(send=AsyncMock())
    docs.navigation = loop.create_future()
    docs.navigation.set_result(None)
    docs.page = Mock(
        on=handlers.__setitem__,
        content=AsyncMock(return_value="<main/>"),
        wait_for_function=AsyncMock(),
        wait_for_load_state=AsyncMock(),
        close=AsyncMock(),
    )
    source = SimpleNamespace(url=URL, status_code=200, state=state, body="<main/>")
    await docs.commit(source, AsyncMock())
    return docs, handlers, clock


def resource(*, method="GET", kind="script", url=URL + ".js", status=200):
    return Mock(method=method, resource_type=kind, url=url, existing_response=SimpleNamespace(status=status))


async def test_active_app_gets_one_bounded_wait_for_the_same_root(monkeypatch):
    docs, events, clock = await mounted(monkeypatch)
    script = resource()
    events["request"](script)
    handle = Mock(dispose=AsyncMock())

    async def wait(predicate, *, timeout, **kwargs):
        if timeout == 12000:
            clock.return_value += 11
            events["requestfinished"](script)
            events["request"](resource(kind="fetch"))
            clock.return_value += 1
            raise BrowserTimeout("delayed mount")
        return handle

    docs.page.wait_for_function.side_effect = wait
    assert await docs.content() == "<main/>"
    first, last = docs.page.wait_for_function.await_args_list
    assert first.args == last.args
    assert first.kwargs == dict(last.kwargs, timeout=12000)
    assert last.kwargs == {"arg": "__nuxt", "polling": 150, "timeout": 3000}
    handle.dispose.assert_awaited_once()
    assert docs.app_readiness == {"ready": 1}
    await docs.content()
    assert docs.page.wait_for_function.await_count == 2
    docs.resource_handler.assert_not_awaited()


@pytest.mark.parametrize(
    "timeout,deadline,overrun,expected",
    [
        (30, 48, 0, [12000, 3000]),
        (30, 48, 1, [12000, 2000]),
        (30, 48, 3, [12000]),
        (13, 48, 0, [12000, 1000]),
        (30, 16, 0, [12000, 1000]),
        (30, 3, 0, []),
    ],
)
async def test_busy_app_respects_wait_limits(monkeypatch, timeout, deadline, overrun, expected):
    docs, events, clock = await mounted(monkeypatch, timeout=timeout, deadline=deadline)
    events["request"](resource())

    async def wait(*args, timeout, **kwargs):
        clock.return_value += timeout / 1000 + overrun
        xhr = resource(kind="xhr")
        events["request"](xhr)
        events["requestfinished"](xhr)
        raise BrowserTimeout("empty")

    docs.page.wait_for_function.side_effect = wait
    await docs.content()
    assert [c.kwargs["timeout"] for c in docs.page.wait_for_function.await_args_list] == expected
    assert docs.app_readiness == ({"timed_out": 1} if expected else {"budget_exhausted": 1})


@pytest.mark.parametrize(
    "case",
    ["failed", "http_error", "no_response", "foreign", "post", "image", "stale", "drained", "idle"],
)
async def test_no_grace_without_recent_success_and_pending_work(monkeypatch, case):
    docs, events, clock = await mounted(monkeypatch)
    req = resource(
        url="https://other.test/a" if case == "foreign" else URL,
        method="POST" if case == "post" else "GET",
        kind="image" if case == "image" else "script",
        status=403 if case == "http_error" else 200,
    )
    if case == "no_response":
        del req.existing_response
    if case != "idle":
        events["request"](req)
        if case != "drained":
            events["request"](resource(kind="fetch"))

    async def wait(*args, **kwargs):
        if case == "idle":
            events["request"](req)
            events["request"](resource(kind="fetch"))
        clock.return_value += 9 if case == "stale" else 12
        events["requestfailed" if case == "failed" else "requestfinished"](req)
        clock.return_value = 112
        raise BrowserTimeout("empty")

    docs.page.wait_for_function.side_effect = wait
    await docs.content()
    docs.page.wait_for_function.assert_awaited_once()
    assert docs.app_readiness == {"timed_out": 1}


@pytest.mark.parametrize("options", [{"root": ""}, {"timeout": 4}, {"state": "challenge"}])
async def test_ineligible_pages_install_no_progress_observers(monkeypatch, options):
    docs, events, _ = await mounted(monkeypatch, **options)
    assert set(events) == {"pageerror"}
    docs.page.wait_for_function.side_effect = BrowserTimeout("empty")
    await docs.content()
    assert docs.page.wait_for_function.await_count == (0 if options.get("root") == "" else 1)
