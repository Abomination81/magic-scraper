"""Missing listings can be recovered only with independent same-product evidence."""

import json

import httpx
import pytest

from magic_scraper import keychain_results
from magic_scraper.models import DiscoveryRequest
from magic_scraper.page_scrape import scrape_pages
from magic_scraper.transport import Transport


OLD = "/old/blue-bottle/AB_12345%2F09.html"
NEW = "/product/blue-bottle/AB12345-09"


@pytest.fixture
def listing(tmp_path, monkeypatch):
    monkeypatch.setattr(keychain_results, "ROOT", tmp_path / "runs")
    hits = []

    async def run(
        status=404,
        *,
        offer="AB12345-09",
        name="Blue Bottle",
        link=NEW,
        explicit="",
        limit=8,
        candidate_status=200,
        location="",
        disallow=False,
        original=OLD,
        related=False,
    ):
        def handler(req):
            path = req.url.raw_path.decode()
            hits.append(path)
            if path == "/robots.txt":
                rules = "Disallow: /product/" if disallow else "Allow: /"
                return httpx.Response(200, text="User-agent: *\n" + rules)
            if path == original:
                return httpx.Response(
                    status,
                    headers={"Content-Type": "text/html"},
                    text=f'<head><link rel="canonical" href="{link}"></head><body>Missing</body>',
                )
            if location and path == NEW:
                return httpx.Response(301, headers={"Location": location})
            item = {"@type": "Product", "name": name, "sku": offer, "offers": {"price": "4.99"}}
            extra = ""
            if related:
                extra = """<table><tr><th>sku</th><th>price</th><th>availability</th></tr>
                    <tr><td>Z-101</td><td>89.95</td><td>InStock</td></tr>
                    <tr><td>Z-102</td><td>19.95</td><td>InStock</td></tr></table>"""
            return httpx.Response(
                candidate_status,
                headers={"Content-Type": "text/html"},
                text=f'<script type="application/ld+json">{json.dumps(item)}</script>' + extra,
            )

        request = DiscoveryRequest(
            url="http://127.0.0.1" + original,
            allow_private=True,
            max_pages=1,
            max_requests=limit,
            delay=0,
            browser="off",
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await scrape_pages(
                request,
                transport=Transport(request, client=client),
                want=["sku", "price", "availability"],
                replacement_url=explicit,
                use_memory=False,
            )

    return run, hits


async def test_decimal_model_slug_preserves_version(listing):
    run, hits = listing
    old = OLD.replace("blue-bottle", "blue-bottle-5.4")
    new = NEW.replace("blue-bottle", "blue-bottle-5.4")
    result = await run(original=old, explicit=new, name="Blue Bottle 5.4")
    assert hits == ["/robots.txt", old, new]
    assert result["listing_recovery"]["verified"]
    assert result["preview"]["records"] == [{"sku": "AB12345-09", "price": "4.99"}]


async def test_unrelated_table_cannot_supplant_verified_replacement(listing):
    run, _ = listing
    result = await run(related=True)
    assert result["listing_recovery"]["verified"]
    assert result["preview"]["records"] == [{"sku": "AB12345-09", "price": "4.99"}]


@pytest.mark.parametrize("status", [404, 410])
@pytest.mark.parametrize("explicit", [True, False])
async def test_matching_listing_keeps_original_status_and_shared_budget(listing, status, explicit):
    run, hits = listing
    result = await run(status, link="" if explicit else NEW, explicit=NEW if explicit else "")
    assert hits == ["/robots.txt", OLD, NEW]
    assert result["requests"] == 3
    assert result["listing_recovery"]["original_status"] == status
    assert result["listing_recovery"]["verified"]
    assert result["preview"]["records"] == [{"sku": "AB12345-09", "price": "4.99"}]


@pytest.mark.parametrize("status", [200, 401, 403])
async def test_only_missing_urls_trigger_recovery(listing, status):
    run, hits = listing
    result = await run(status, explicit=NEW)
    assert "listing_recovery" not in result and NEW not in hits


@pytest.mark.parametrize(
    "link",
    [
        "https://shop.invalid" + NEW,
        NEW + "?sku=9",
        NEW.replace("-09", "-10"),
        NEW.replace("blue", "red"),
        "/products",
        OLD,
    ],
)
async def test_mismatched_url_is_never_requested(listing, link):
    run, hits = listing
    result = await run(link=link)
    assert result["stop"] == "not_found" and hits == ["/robots.txt", OLD]


@pytest.mark.parametrize(
    "options",
    [
        {"offer": "AB12345-11"},
        {"offer": ""},
        {"name": "Blue Bottle Large"},
        {"location": "/catalog"},
    ],
)
async def test_product_and_variant_must_be_independently_verified(listing, options):
    run, hits = listing
    result = await run(**options)
    assert result["stop"] == "not_found"
    assert not result["listing_recovery"]["verified"]
    assert "run_id" not in result and NEW in hits


@pytest.mark.parametrize(
    ("options", "stop"),
    [
        ({"limit": 2}, "budget_exhausted"),
        ({"disallow": True}, "robots_disallow"),
        ({"candidate_status": 403}, "forbidden"),
        ({"candidate_status": 410}, "not_found"),
    ],
)
async def test_failed_candidate_preserves_controls_and_stops(listing, options, stop):
    run, hits = listing
    result = await run(**options)
    assert result["stop"] == stop
    assert hits.count(NEW) == int("candidate_status" in options)
    assert result["listing_recovery"]["original_status"] == 404
    assert not result["listing_recovery"]["verified"] and "run_id" not in result
