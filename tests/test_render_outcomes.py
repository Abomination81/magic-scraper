"""Rendered DOM diagnostics without a browser process or network access."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from magic_scraper.models import DiscoveryRequest, Observation
from magic_scraper.page_extract import selectors
from magic_scraper.pages import render
from magic_scraper.pages.progress import PageRun
from magic_scraper.pages.render import render_page
from magic_scraper.pages.results import _summary


async def render_outcome(html, *, row="", idle_timeout=False):
    api = pytest.importorskip("playwright.async_api")
    request = DiscoveryRequest(url="https://shop.test/items", max_pages=1, browser="chromium")
    discovery = SimpleNamespace(request=request, transport=SimpleNamespace(requests=1, bytes=len(html)))
    source = Observation(url=request.url, requested_url=request.url, status_code=200, body=html)
    wait_for_load_state = AsyncMock(side_effect=api.TimeoutError("idle") if idle_timeout else None)
    documents = SimpleNamespace(
        context=None,
        page=Mock(wait_for_load_state=wait_for_load_state),
        commit=AsyncMock(),
        content=AsyncMock(return_value=html),
        close_page=AsyncMock(),
    )
    page, failure, _ = await render_page(
        None, discovery, source, request.url, selectors(row, {}, ""), "", 0, [], 1, documents=documents
    )
    assert not failure
    plan = SimpleNamespace(
        request=request, row=row, fields={}, row_path=None, htmx=False, force_render=True, revalidate=False
    )
    run = PageRun(plan, discovery, observation=source, engine="chromium")
    await run.accept(page)
    return page, _summary(run)


@pytest.mark.parametrize("body", ["", '<div id="app"></div>', "<main>Loading…</main>"])
async def test_scripted_page_without_a_results_container(body):
    page, summary = await render_outcome(body + "<script></script>", idle_timeout=True)
    assert "scripted_page_without_records" in page.warnings
    assert "unpopulated_results_container" not in page.warnings
    assert "browser_network_idle_timeout:1" in page.warnings
    assert summary["stop"] == "results_unavailable"
    assert summary["status"] == "no_match" and summary["suggested_tool"] == "explore_site"


@pytest.mark.parametrize(
    "body,warning",
    [
        ('<div id="search-results"></div>', "unpopulated_results_container"),
        ('<div role="feed"></div>', "unpopulated_results_container"),
        ('<ul role="list" aria-busy="true"></ul>', "unpopulated_results_container"),
        ("<main>Search temporarily unavailable</main>", "search_service_unavailable"),
    ],
)
async def test_specific_search_warning_survives_rendering(body, warning):
    page, summary = await render_outcome(body + "<script></script>")
    assert page.warnings == [warning]
    assert summary["stop"] == "results_unavailable"


async def test_scripted_selector_miss_keeps_its_stop():
    page, summary = await render_outcome("<script></script>", row=".missing")
    assert "unpopulated_results_container" not in page.warnings
    assert summary["stop"] == "no_selector_matches"


async def test_dom_byte_limit_also_applies_after_a_second_read(monkeypatch):
    pytest.importorskip("playwright.async_api")
    request = DiscoveryRequest(url="https://shop.test/items", max_response_bytes=1024)
    discovery = SimpleNamespace(request=request, transport=SimpleNamespace(requests=1))
    source = Observation(url=request.url, requested_url=request.url, status_code=200)
    # A later snapshot can exceed the limit in UTF-8 bytes even with fewer characters.
    content = AsyncMock(side_effect=["<title>Verify you are human</title>", "<p>" + "é" * 600 + "</p>"])
    page = Mock(wait_for_load_state=AsyncMock(), content=content, url=request.url)
    documents = SimpleNamespace(
        context=None, page=page, commit=AsyncMock(), content=content, close_page=AsyncMock()
    )
    monkeypatch.setattr(render.captcha, "solve_page", AsyncMock(return_value=""))
    with pytest.raises(ValueError, match="rendered_dom_limit"):
        await render_page(
            None, discovery, source, request.url, selectors("", {}, ""), "", 0, [], 1, documents=documents
        )
    documents.close_page.assert_awaited_once()
