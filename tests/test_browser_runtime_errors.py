"""Timeouts with empty messages still need cleanup and their original error type."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from magic_scraper import browser
from magic_scraper.browser_runtime import BrowserRuntime


@pytest.fixture
def driver(monkeypatch):
    fake = SimpleNamespace(chromium=SimpleNamespace(launch=AsyncMock()), stop=AsyncMock())
    manager = SimpleNamespace(start=AsyncMock(return_value=fake))
    monkeypatch.setattr("playwright.async_api.async_playwright", lambda: manager)
    return fake


@pytest.mark.parametrize("failure", [asyncio.CancelledError, TimeoutError])
async def test_empty_probe_failure_keeps_original_error_and_closes_browser(driver, failure):
    runtime = BrowserRuntime("chromium")
    runtime.probe_socket_policy = AsyncMock(side_effect=failure())
    with pytest.raises(failure):
        async with runtime:
            pytest.fail("Probe should have failed")
    driver.chromium.launch.return_value.close.assert_awaited_once()
    driver.stop.assert_awaited_once()
    assert runtime.notes[-1]["reason"] == failure.__name__
    assert runtime.browser is None and runtime.playwright is None


async def test_timeout_during_auto_detection_still_tries_next_engine(driver):
    runtime = BrowserRuntime("auto")
    runtime.obscura = AsyncMock(side_effect=TimeoutError())
    runtime.probe_socket_policy = AsyncMock()
    async with runtime:
        assert runtime.selected == "chromium"
        assert runtime.notes[0]["reason"] == "TimeoutError"
    driver.stop.assert_awaited_once()


async def test_timeout_defers_discovery_even_when_message_is_empty(monkeypatch):
    discovery = SimpleNamespace(
        request=SimpleNamespace(url="https://fixture.example/", browser="auto"),
        transport=SimpleNamespace(in_scope=lambda _: True),
        robots_allowed=AsyncMock(return_value=True),
        warnings=[],
        defer=Mock(),
    )
    monkeypatch.setattr(browser, "chromium_capture", AsyncMock(side_effect=TimeoutError()))
    await browser.capture(discovery)
    assert discovery.warnings[0]["reason"] == "auto:TimeoutError"
    discovery.defer.assert_called_once_with(discovery.request.url, "browser_unavailable_or_failed")


async def test_process_already_exited_during_cleanup(driver):
    runtime = BrowserRuntime("obscura")
    runtime.playwright = driver
    runtime.process = SimpleNamespace(
        returncode=None, terminate=Mock(side_effect=ProcessLookupError), wait=AsyncMock()
    )
    await runtime.__aexit__()
    driver.stop.assert_awaited_once()
    assert runtime.process is None
