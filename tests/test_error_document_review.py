"""Render, project and replay intercepted offers without a browser or network."""

import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from magic_scraper import keychain_results
from magic_scraper.browser_document import ChromiumDocuments
from magic_scraper.keychain import read_result
from magic_scraper.models import DiscoveryRequest, Observation
from magic_scraper.page_scrape import scrape_pages
from magic_scraper.pages import reader, render

URL = "https://shop.test/item/mug"
API = "https://shop.test/api/details"
ITEM = {"slug": "mug", "name": "Tea mug", "code": "0012", "price": 19}
OFFER = {"sku": "0012", "price": "19"}
ERROR = """<img src="/status.svg" alt="500"><h1>Упс… Что-то пошло не так</h1>
<p>Сервер столкнулся с неожиданной ошибкой, которая помешала ему выполнить запрос.
Мы работаем над исправлением, а пока попробуйте перезагрузить страницу.</p>
<a href="/">Вернуться на сайт</a>"""


@pytest.fixture
def capture(monkeypatch, tmp_path):
    pytest.importorskip("playwright.async_api")
    monkeypatch.setattr(keychain_results, "ROOT", tmp_path / "runs")

    async def run(html, *, raw=None, **options):
        payload = {"meta": {"micro_marking": {"product": ITEM}}}
        if raw:
            payload["items"] = [raw]
        source = Observation(
            url=URL,
            requested_url=URL,
            status_code=200,
            state="accessible",
            headers={"content-type": "text/html"},
            body='<div id="app"></div>',
        )
        response = Observation(
            url=API,
            requested_url=API,
            status_code=200,
            state="accessible",
            headers={"content-type": "application/json"},
            body_bytes=json.dumps(payload).encode(),
        )
        monkeypatch.setattr(reader, "fetch", AsyncMock(return_value=source))
        monkeypatch.setattr(render, "fetch", AsyncMock(return_value=response))

        async def commit(source, intercept):
            request = SimpleNamespace(method="GET", resource_type="fetch", url=API)
            await intercept(SimpleNamespace(request=request, fulfill=AsyncMock()))

        documents = ChromiumDocuments(None, None)
        documents.page = Mock(wait_for_load_state=AsyncMock(), close=AsyncMock())
        documents.commit = commit
        documents.content = AsyncMock(return_value=html)
        monkeypatch.setattr(reader, "ChromiumDocuments", Mock(return_value=documents))
        result = await scrape_pages(
            DiscoveryRequest(url=URL, browser="chromium", max_pages=1),
            browser_factory=lambda mode: nullcontext(SimpleNamespace(selected=mode)),
            force_render=True,
            use_memory=False,
            capture_replay=True,
            want=["sku", "price"],
            **options,
        )
        replay = await read_result(result["run_id"], replay=True)
        assert replay["status"] == "unchanged" and replay["requests"] == 0
        return result

    return run


@pytest.mark.parametrize(
    "html",
    [
        ERROR,
        "<h1>503 Service Unavailable</h1><p>Please try again later.</p>",
        "<title>HTTP 502</title><h1>Bad Gateway</h1>",
    ],
)
async def test_only_server_error_holds_projected_offer_and_preserves_evidence(capture, html):
    raw = {"category": "Kitchen"}
    result = await capture(html, raw=raw)
    assert result["sniper"]["identity_issue"] == "error_document"
    assert result["product_hold"]["rows"] == 1
    assert "records" not in result["sections"] and "records" not in result["preview"]
    rid = result["run_id"]
    assert (await read_result(rid, "network_records"))["rows"] == [raw]
    assert (await read_result(rid, "review_records"))["rows"] == [OFFER]
    assert (await read_result(rid, "product_details"))["rows"] == [dict(OFFER, name=ITEM["name"])]
    evidence = (await read_result(rid, "product_evidence"))["rows"][0]
    assert evidence["error_document"] is True
    for key, value in OFFER.items():
        assert evidence["observations"][key] == {"network_metadata": value}
    ranges = (await read_result(rid, "pages"))["rows"][0]["ranges"]
    assert "records" not in ranges and ranges["review_records"]["rows"] == 1


@pytest.mark.parametrize(
    "html",
    [
        '<div id="app"></div>',
        '<img src="/photo" alt="500"><p>Loading…</p>',
        "<main hidden>500 Internal Server Error</main>",
        "<title>500 ml Tea mug</title><main>Server error</main>",
        "<h1>Internal Server Error</h1><p>How to troubleshoot a failed request.</p>",
        "<h1>Tea mug</h1>" + ERROR,
        "<h1>500 Internal Server Error</h1><p>Tea mug, $19</p>",
    ],
)
async def test_metadata_only_app_or_error_mention_keeps_offer(capture, html):
    result = await capture(html)
    assert result["preview"]["records"] == [OFFER]
    assert result["sniper"]["field_sources"]["sku"] == "network_metadata"
    assert "product_hold" not in result


async def test_independent_page_offer_keeps_precedence(capture):
    markup = '<meta itemprop="price" content="22"><meta itemprop="sku" content="A-7">'
    result = await capture(markup + ERROR)
    assert result["preview"]["records"] == [{"sku": "A-7", "price": "22"}]
    assert "product_hold" not in result


async def test_explicit_raw_network_projection_is_independent(capture):
    raw = {"code": "B-5", "amount": "28"}
    result = await capture(ERROR, raw=raw, field_paths={"sku": "/code", "price": "/amount"})
    assert result["preview"]["records"] == [{"sku": "B-5", "price": "28"}]
    assert "product_hold" not in result
    assert (await read_result(result["run_id"], "network_records"))["rows"] == [raw]
