"""The initial response can only be discarded for guaranteed HTML renders."""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest

from magic_scraper import keychain_results, page_extract
from magic_scraper.browser_runtime import BrowserRuntime
from magic_scraper.models import DiscoveryRequest, Observation
from magic_scraper.page_extract import Page, extract_html, selectors
from magic_scraper.page_scrape import scrape_pages
from magic_scraper.pages import reader

URL = "https://shop.test/item"
OFFER = '<main data-sku="A-123" data-price="9"></main>'


def test_probe_is_disposable_and_isolated():
    selection = selectors("", {}, "")
    first = extract_html(OFFER, URL, selection, render_probe=True)
    assert not first.sections
    first.warnings.append("discard")
    first.sections["records"] = [{"stale": True}]
    assert extract_html(OFFER, URL, selection, render_probe=True) == Page("html")
    assert extract_html(OFFER, URL, selection).sections["records"][0]["sku"] == "A-123"


@pytest.mark.parametrize("content,expected", [("", "__nuxt"), (OFFER, ""), ("Loading", "")])
def test_possible_mount_preserves_full_extraction(content, expected):
    body = content + '<div id="__nuxt"></div><script>void 0</script>'
    selection = selectors("", {}, "")
    page = extract_html(body, URL, selection, render_probe=True)
    assert page == extract_html(body, URL, selection)
    assert page.empty_app_root == expected


@pytest.fixture
def read(monkeypatch, tmp_path):
    monkeypatch.setattr(keychain_results, "ROOT", tmp_path / "runs")
    monkeypatch.setattr(reader, "render_page", AsyncMock(side_effect=RuntimeError))

    @asynccontextmanager
    async def runtime(mode):
        browser = BrowserRuntime(mode)
        browser.selected = mode
        yield browser

    async def run(body, mime="Text/HTML; charset=utf-8", *, url=URL, force=True, **options):
        request = DiscoveryRequest(url=url, max_pages=1, browser="chromium")
        obs = Observation(
            requested_url=url,
            url=url,
            state="accessible",
            status_code=200,
            headers={"content-type": mime},
            body=body,
            body_bytes=body.encode(),
        )
        monkeypatch.setattr(reader, "fetch", AsyncMock(return_value=obs))
        return await scrape_pages(
            request, browser_factory=runtime, force_render=force, use_memory=False, **options
        )

    return run


async def test_failed_forced_render_never_returns_raw_offer(read, monkeypatch):
    products = Mock(wraps=page_extract.product_details)
    monkeypatch.setattr(page_extract, "product_details", products)
    result = await read(OFFER)
    products.assert_not_called()
    assert result["stop"] == "render_failed" and result["pages"] == 0
    assert result["errors"][0]["error"] == "RuntimeError"
    assert not result.get("preview", {}).get("records")

    fallback = await read(OFFER, force=False)
    assert fallback["preview"]["records"][0]["sku"] == "A-123"
    assert "render_failed:RuntimeError" in fallback["warnings"]


async def test_file_uses_normal_extraction(read):
    result = await read("sku,price\nA,12\n", "text/csv", url=URL + ".csv")
    assert result["kind"] == "csv" and result["preview"]["records"] == [{"sku": "A", "price": "12"}]
    reader.render_page.assert_not_awaited()


async def test_dashboard_uses_tableau(read, monkeypatch):
    dashboard = Page("tableau", sections={"records": [{"total": 3}]})
    monkeypatch.setattr(reader, "tableau_pages", AsyncMock(return_value=([dashboard], "")))
    result = await read('<div id="tsConfigContainer"></div>', url="https://shop.test/views/book/sheet")
    assert result["engine"] == "tableau_embedding_api"
    assert result["preview"]["records"] == [{"total": 3}]
    reader.render_page.assert_not_awaited()
