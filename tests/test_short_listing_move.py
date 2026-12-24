"""Only an independently identified item may replace a route lost in a category move."""

import httpx
import pytest
from unittest.mock import AsyncMock

from magic_scraper import keychain_results
from magic_scraper.keychain import read_result
from magic_scraper.models import DiscoveryRequest
from magic_scraper.page_scrape import scrape_pages
from magic_scraper.transport import Transport

ROOT = "https://store.test"
PRODUCT = "/light-blue-underwater-mask"
ORIGINAL = "/swim/face-masks" + PRODUCT
TITLE = "Light Blue Underwater Mask"


@pytest.fixture
def browse(tmp_path, monkeypatch):
    monkeypatch.setattr(keychain_results, "ROOT", tmp_path / "runs")
    hits = []

    async def get(
        *,
        original=ORIGINAL,
        replacement=ROOT + PRODUCT,
        sku="0047",
        merchant="0047",
        title=TITLE,
        canonical=PRODUCT,
        redirect="/",
        denied=False,
        limit=8,
        status=200,
    ):
        def handler(req):
            hits.append(req.url.path)
            if req.url.path == "/robots.txt":
                return httpx.Response(
                    200, text="User-agent: *\n" + ("Disallow: " + PRODUCT if denied else "Allow: /")
                )
            if str(req.url) == ROOT + original.partition("#")[0]:
                return httpx.Response(302, headers={"Location": redirect})
            if req.url.path == "/light-blue-underwater-mask":
                return httpx.Response(
                    status,
                    html=f"""<html><head><link rel="canonical" href="{canonical}">
                    <script type="application/ld+json">{{"@type":"Product","name":"{title}","sku":"{merchant}",
                    "offers":{{"price":"35.00","priceCurrency":"EUR","availability":"InStock"}}}}</script></head>
                    <body><main><h1>{title}</h1></main></body></html>""",
                )
            return httpx.Response(200, html="<h1>Welcome</h1>")

        spec = DiscoveryRequest(
            url=ROOT + original, max_pages=1, max_requests=limit, browser="off", delay=0, allow_private=True
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            tr = Transport(spec, client=client)
            tr.public_address = AsyncMock(return_value=True)
            return await scrape_pages(
                spec,
                transport=tr,
                want=["sku", "price", "availability"],
                replacement_url=replacement,
                replacement_sku=sku,
                use_memory=False,
                capture_replay=True,
            )

    return get, hits


async def test_supplied_sku_heading_and_canonical_verify_a_shortened_route(browse):
    get, hits = browse
    res = await get()
    assert hits == ["/robots.txt", ORIGINAL, "/", PRODUCT]
    assert res["listing_recovery"]["verified"] and res["listing_recovery"]["redirected_to"] == ROOT + "/"
    assert res["listing_recovery"]["original"] == ROOT + ORIGINAL
    assert res["listing_recovery"]["original_status"] == 302
    assert res["listing_recovery"]["redirected_status"] == 200
    assert res["preview"]["records"] == [dict(sku="0047", price="35.00", availability="InStock")]
    assert (await read_result(res["run_id"], replay=True))["status"] == "unchanged"


@pytest.mark.parametrize(
    "params",
    [
        dict(sku=""),
        dict(original=ORIGINAL + "?sku=47"),
        dict(original=ORIGINAL + "#variant=12"),
        dict(original="/category123" + PRODUCT),
        dict(replacement=ROOT + PRODUCT + "?variant=12"),
        dict(replacement="https://another.test" + PRODUCT),
        dict(redirect="/catalog"),
        dict(redirect="/?category=blue"),
        dict(replacement=ROOT + PRODUCT + "-deluxe"),
    ],
)
async def test_do_not_read_unbound_candidate(browse, params):
    get, hits = browse
    result = await get(**params)
    assert PRODUCT not in hits and "listing_recovery" not in result


@pytest.mark.parametrize(
    "params",
    [
        dict(merchant="47"),
        dict(title="Light Blue Underwater Mask 2"),
        dict(canonical="/other"),
        dict(title=""),
    ],
)
async def test_unverified_alternative_cannot_escape_as_product_data(browse, params):
    get, hits = browse
    res = await get(**params)
    assert not res["listing_recovery"]["verified"]
    assert res["stop"] == "listing_identity_unverified" and not res.get("run_id")
    assert not res.get("preview", {}).get("records")


@pytest.mark.parametrize("params", [dict(denied=True), dict(limit=3), dict(status=403)])
async def test_original_limits_apply_to_replacement(browse, params):
    get, hits = browse
    res = await get(**params)
    assert not res.get("listing_recovery", {}).get("verified")
    assert hits.count(PRODUCT) == (1 if "status" in params else 0)
    assert not res.get("run_id")
