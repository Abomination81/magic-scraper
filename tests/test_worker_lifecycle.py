"""Worker observers follow the lifetime of their own page."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from magic_scraper.worker_policy import WorkerPolicy, install, new_page


async def test_closed_pages_release_only_their_own_observers():
    api = pytest.importorskip("playwright.async_api")
    async with api.async_playwright() as pw:
        if not Path(pw.chromium.executable_path).is_file():
            pytest.skip("Chromium not installed")
        browser = await pw.chromium.launch()
        context = await browser.new_context(service_workers="block")
        policy = await install(context, browser)
        try:
            global_sessions = list(policy.sessions)
            live = await new_page(context)
            live_sessions, live_targets = list(policy.sessions), set(policy.related)
            for _ in range(4):
                page = await new_page(context)
                await page.set_content("<p>Local document</p>")
                assert len(policy.related) == len(live_targets) + 1
                await page.close()
                await policy.ensure(live)
                assert set(policy.pending) == {live}
                assert policy.sessions == live_sessions
                assert policy.related == live_targets
            await live.close()
            assert not policy.pending and not policy._page_sessions and not policy.related
            assert policy.sessions == global_sessions
        finally:
            await context.close()
            await policy.close()
            await browser.close()


@pytest.mark.parametrize("outcome", ["success", "failure", "shutdown"])
async def test_close_during_attachment_collects_late_result(outcome):
    started, release = asyncio.Event(), asyncio.Event()
    listeners = {}
    page = Mock(once=listeners.__setitem__)
    page.is_closed.return_value = False
    session = Mock(send=AsyncMock(return_value={"targetInfo": {"targetId": "local"}}))
    context = Mock(new_cdp_session=AsyncMock(return_value=session))
    policy = WorkerPolicy(context, None)

    async def observe(*args):
        started.set()
        await release.wait()
        if outcome == "failure":
            raise RuntimeError("target closed")

    policy.related_session = Mock(send=observe)
    async with asyncio.timeout(2):
        policy.created(page)
        await started.wait()
        attachment = policy.pending[page]
        page.is_closed.return_value = True
        listeners.pop("close")(page)
        if outcome == "shutdown":
            await policy.close()
            assert attachment.cancelled()
        else:
            release.set()
            await asyncio.wait([attachment])
        assert not policy.pending and not policy.sessions and not policy.related
        await policy.close()
