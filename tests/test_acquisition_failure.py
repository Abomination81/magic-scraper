"""Failure evidence must identify the failed request without exposing URLs."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest

from magic_scraper import keychain, keychain_results
from magic_scraper.models import DiscoveryRequest
from magic_scraper.page_scrape import scrape_pages
from magic_scraper.transport import Transport


async def read(handler):
    spec = DiscoveryRequest(
        url="http://127.0.0.1/first?token=private-url-fixture",
        allowed_hosts=["127.0.0.1:8000"],
        allow_private=True,
        delay=0,
        browser="off",
        max_pages=1,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await scrape_pages(spec, use_memory=False, transport=Transport(spec, client=client))


@pytest.mark.parametrize(("status", "resource"), [(410, "gone"), (404, "not_found")])
async def test_document_trace_keeps_redirect_status_without_sensitive_data(status, resource):
    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.path == "/first":
            return httpx.Response(301, headers={"location": "/second?password=private"})
        return httpx.Response(status, text="private")

    result = await read(handler)
    failure = result["acquisition_failure"]
    assert failure["stage"] == "document" and failure["resource"] == resource
    assert [hop["status_code"] for hop in failure["document_trace"]] == [301, status]
    assert "private" not in json.dumps(failure)
    assert result["stop"] == "not_found"


async def test_rules_failure_never_counts_as_product_denial():
    def handler(req):
        assert req.url.path == "/robots.txt"
        return httpx.Response(403)

    failure = (await read(handler))["acquisition_failure"]
    assert failure["stage"] == "site_rules" and failure["document_trace"] == []
    assert failure["rules"] == {"status_code": 403, "state": "forbidden"}


async def test_rules_redirect_does_not_overwrite_the_last_document_status():
    def handler(req):
        if req.url.path == "/robots.txt":
            text = "User-agent: *\nDisallow: /second" if req.url.port == 8000 else "User-agent: *\nAllow: /"
            return httpx.Response(200, text=text)
        assert req.url.path == "/first"
        return httpx.Response(302, headers={"location": "http://127.0.0.1:8000/second"})

    failure = (await read(handler))["acquisition_failure"]
    assert failure["stage"] == "site_rules" and failure["reason"] == "robots_disallow"
    assert failure["rules"]["status_code"] == 200
    assert [hop["status_code"] for hop in failure["document_trace"]] == [302]


async def test_failure_archive_is_opt_in_private_and_verifiable(tmp_path, monkeypatch):
    result = await read(lambda req: httpx.Response(404, text="private-body-fixture"))
    monkeypatch.setattr(keychain_results, "ROOT", tmp_path / "receipts")
    monkeypatch.setattr(keychain, "scrape_pages", AsyncMock(side_effect=lambda *a, **kw: dict(result)))
    url = "http://127.0.0.1/first?token=private-url-fixture"
    unsaved = await keychain.scrape(url)
    assert "failure_run_id" not in unsaved and not keychain_results.ROOT.exists()
    saved = await keychain.scrape(url, save_failure=True, strict=True)
    assert saved["status"] == "failed" and "run_id" not in saved
    key = saved["failure_run_id"]
    details = await keychain.read_result(key, section="acquisition_failure", verify_full=True)
    assert details["rows"] == [saved["acquisition_failure"]]
    folder = keychain_results.run_path(key)
    for file in folder.iterdir():
        if file.is_file():
            content = file.read_bytes()
            assert b"private-url-fixture" not in content
            assert b"private-body-fixture" not in content
    section = folder / "acquisition_failure.jsonl"
    section.write_bytes(section.read_bytes().replace(b"404", b"410"))
    with pytest.raises(ValueError, match="changed"):
        await keychain.read_result(key, section="acquisition_failure", verify_full=True)


@pytest.mark.parametrize(
    ("extra", "expected"),
    [("", "different_item"), ('<input name="items[0.base][asin]" value="P987654321">', "conflicting_fields")],
)
async def test_product_review_requires_a_confirmed_alternate(tmp_path, monkeypatch, extra, expected):
    monkeypatch.setattr(keychain_results, "ROOT", tmp_path / "receipts")
    markup = f"""<html><head><link rel="canonical" href="/dp/M123456789"></head><body>
        <div id="title_feature_div" data-csa-c-asin="M123456789">
          <h1><span id="productTitle">Lamp, blue</span></h1></div>
        <div id="buybox"><form id="addToCart">
          <input type="hidden" name="ASIN" value="M123456789">{extra}</form></div></body></html>"""

    def handler(req):
        return httpx.Response(404) if req.url.path == "/robots.txt" else httpx.Response(200, html=markup)

    spec = DiscoveryRequest(
        url="https://www.amazon.test/gp/product/P987654321/ref=test",
        allow_private=True,
        browser="off",
        max_pages=1,
        delay=0,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        transport = Transport(spec, client=client)
        transport.public_address = AsyncMock(return_value=True)
        result = await scrape_pages(spec, transport=transport, want=["sku", "price"])
    assert result["sniper"]["conflicting_fields"] == ["sku"]
    assert result["sniper"]["product_review"] == expected
