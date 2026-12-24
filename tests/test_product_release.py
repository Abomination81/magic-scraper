"""Ambiguous offers stay available for inspection without being reported as purchases."""

from unittest.mock import AsyncMock
import httpx
import pytest

from magic_scraper import keychain_results as store
from magic_scraper.keychain import read_result
from magic_scraper.models import DiscoveryRequest
from magic_scraper.page_batch import merge
from magic_scraper.page_scrape import scrape_pages
from magic_scraper.transport import Transport


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "ROOT", tmp_path / "results")


async def read(html, *, original="/product", final="", strict=False, want=None, **options):
    root = "https://www.amazon.test" if original.startswith("/dp/") else "https://shop.test"

    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if final and request.url == httpx.URL(root + original):
            return httpx.Response(302, headers={"Location": final})
        return httpx.Response(200, html=html)

    req = DiscoveryRequest(url=root + original, browser="off", allow_private=True, delay=0, max_pages=1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        tr = Transport(req, client=client)
        tr.public_address = AsyncMock(return_value=True)
        return await scrape_pages(
            req,
            transport=tr,
            use_memory=False,
            strict=strict,
            want=want or ["price", "sku"],
            capture_replay=True,
            **options,
        )


OFFER = '<main><meta itemprop="price" content="12"><meta itemprop="sku" content="0012"></main>'
CONFLICT = OFFER + '<meta property="product:price:amount" content="88">'


@pytest.mark.parametrize("strict", [False, True])
async def test_conflicts_held_in_preview_saved_ranges_and_automatic_exports(tmp_path, strict):
    res = await read(CONFLICT, strict=strict)
    assert res["product_hold"]["reason"] == "conflicting_fields"
    assert "records" not in res["preview"] and "records" not in res["sections"]
    if strict:
        assert res["strict"]["candidate_rows"] == 1 and res["strict"]["released_rows"] == 0
    rid = res["run_id"]
    assert (await read_result(rid, "review_records"))["rows"] == [{"sku": "0012", "price": "12"}]
    ranges = (await read_result(rid, "pages"))["rows"][0]["ranges"]
    assert ranges["review_records"] == {"rows": 1, "offset": 0} and "records" not in ranges
    with pytest.raises(ValueError, match="review required"):
        await read_result(rid, output_dir=str(tmp_path / "out"))
    assert not (tmp_path / "out").exists()
    assert (await read_result(rid, replay=True))["status"] == "unchanged"


@pytest.mark.parametrize(
    ("original", "final", "reason"),
    [
        ("/collection/café/chalk/p12345", "/caf%C3%A9/blue/p12345", "variant_changed"),
        ("/speaker/red%2Fblue/p12345", "/speaker/blue/p12345", "variant_changed"),
        ("/speaker/red%2Fblue/p12345", "/speaker/red/green/p12345", "variant_unverified"),
        ("/speaker/red%2Fblue/p12345", "/speaker/red/blue/p12345", "variant_unverified"),
        ("/speaker/chalk/p4781720", "/speaker/p4781720", "variant_unverified"),
        ("/shop/lamp/red/12345", "/shop/lamp/blue/12345", "variant_changed"),
        ("/product?variant=blue", "/product?variant=red", "variant_changed"),
        ("/product?childSku=0012", "/product", "variant_unverified"),
        ("/product?sku=11&sku=12", "", "ambiguous_selection"),
        ("/dp/P987654321", "/gp/product/M123456789", "redirected_item"),
    ],
)
async def test_redirect_or_variant_changes_hold_even_price_only(original, final, reason):
    res = await read(OFFER, original=original, final=final, want=["price"])
    assert res["sniper"]["identity_issue"] == reason
    assert "records" not in res["sections"] and res["sections"]["review_records"] == 1
    assert (await read_result(res["run_id"], replay=True))["status"] == "unchanged"


async def test_explicit_item_mismatch_does_not_pollute_batch_or_preview():
    alternate = """<html><head><link rel="canonical" href="/dp/M123456789"></head><body>
        <div id="title_feature_div" data-csa-c-asin="M123456789">
          <h1><span id="productTitle">Lamp, blue</span></h1></div>
        <div id="buybox"><form id="addToCart">
          <input type="hidden" name="ASIN" value="M123456789"></form></div></body></html>"""
    wrong = await read(alternate, original="/dp/P987654321")
    assert wrong["product_hold"]["reason"] == "different_item"
    assert (await read_result(wrong["run_id"], "review_records"))["rows"][0]["sku"] == "M123456789"
    assert (await read_result(wrong["run_id"], replay=True))["status"] == "unchanged"
    good = await read(OFFER, original="/old?variant=blue", final="/new?variant=blue")
    result = merge([wrong, good], {}, ["sku", "price"])
    assert result["sources_with_all_fields"] == 1 and result["product_hold"]["rows"] == 1
    rows = (await read_result(result["run_id"], "records"))["rows"]
    assert rows == [{"sku": "0012", "price": "12"}]
    assert (await read_result(result["run_id"], "sources"))["rows"][0]["product_hold"] == wrong[
        "product_hold"
    ]
    assert (await read_result(result["run_id"], replay=True))["status"] == "unchanged"


@pytest.mark.parametrize(
    ("notice", "excluded"),
    [
        ('<div class="product-end">Predaj produktu skončil</div>', True),
        ('<div class="product-end" hidden>Predaj produktu skončil</div>', False),
        ('<aside><div class="product-end">Predaj produktu skončil</div></aside>', False),
        ('<div class="product-end">Temporarily out of stock</div>', False),
    ],
)
async def test_sale_ended_price_is_evidence_only(notice, excluded):
    item = """<script type="application/ld+json">{"@type":"Product","name":"Lamp","sku":"A12",
        "offers":{"price":"19.90","priceCurrency":"EUR","availability":"OutOfStock"}}</script>"""
    data = await read(item + "<main><h1>Lamp</h1>" + notice + "</main>")
    assert ("price" not in data["preview"]["records"][0]) is excluded
    evidence = (await read_result(data["run_id"], "product_evidence"))["rows"][0]
    assert evidence["observations"]["price"]["json_ld"] == "19.90"
    assert (evidence.get("price_excluded") == "discontinued") is excluded
    assert (await read_result(data["run_id"], replay=True))["status"] == "unchanged"


async def test_discontinued_offer_preserves_independently_correlated_merchant_code():
    markup = """<script type="application/ld+json">{"@type":"Product","name":"Lamp (ZX-20/A)",
      "mpn":"LIGHT CO ZX-20/A","offers":{"price":"39","availability":"OutOfStock"}}</script>
      <main><article><h1>Lamp (ZX-20/A)</h1>
      <p>Kód: LIGHT CO ZX-20/A</p><p>Produktové číslo: ZX-20/A</p>
      <form action="/enquire"><input type="hidden" name="ProductId" value="00045678"></form>
      <img src="/images/00045678/front.jpg"><div class="product-end">Predaj produktu skončil</div>
      </article></main>"""
    result = await read(markup, original="/lamp-00045678", want=["sku", "price", "availability"])
    assert result["preview"]["records"] == [{"sku": "LIGHT CO ZX-20/A", "availability": "OutOfStock"}]
    assert result["sniper"]["missing_fields"] == ["price"]
    assert (await read_result(result["run_id"], replay=True))["status"] == "unchanged"


@pytest.mark.parametrize("fields", [["price"], ["price", "sku", "availability"]])
async def test_discontinued_without_sku_does_not_restore_structured_price(fields):
    html = """<script type="application/ld+json">{"@type":"Product","name":"Archived chair",
      "offers":{"price":"503","availability":"OutOfStock"}}</script>
      <main><h1>Archived chair</h1><div class="product-end">Predaj produktu skončil</div></main>"""
    result = await read(html, want=fields)
    assert result["preview"].get("records", []) == (
        [{"availability": "OutOfStock"}] if "availability" in fields else []
    )
    facts = (await read_result(result["run_id"], "product_evidence"))["rows"][0]
    assert facts["price_excluded"] == "discontinued"
    assert facts["observations"]["price"] == {"json_ld": "503"}


@pytest.mark.parametrize("key", ["price", "/price", "amount"])
async def test_excluded_price_cannot_be_inferred_from_high_price(key):
    html = """<script type="application/ld+json">{"@type":"Product","name":"Archived chair",
      "offers":{"@type":"AggregateOffer","lowPrice":"12","highPrice":"30","availability":"OutOfStock"}}</script>
      <main><h1>Archived chair</h1><div class="product-end">Predaj produktu skončil</div></main>"""
    res = await read(html, want=[key, "availability"])
    assert res["preview"]["records"] == [{"availability": "OutOfStock"}]
    assert res["sniper"]["missing_fields"] == [key]


async def test_unchanged_requested_sku_must_agree_with_offer_even_when_price_only():
    html = """<script type="application/ld+json">{"@type":"Product","name":"Chair","sku":"0012",
        "offers":{"price":"12","priceCurrency":"USD","availability":"InStock"}}</script>
        <main data-sku="0012"></main>"""
    res = await read(html, original="/product?sku=12", strict=True, want=["price"])
    assert res["sniper"]["identity_issue"] == "sku_mismatch"
    assert res["product_hold"]["reason"] == "different_item"
    assert "records" not in res["sections"]
    assert (await read_result(res["run_id"], replay=True))["status"] == "unchanged"


@pytest.mark.parametrize("strict", [True, False])
async def test_currency_conflict_disqualifies_price_without_requesting_currency(strict):
    html = (
        OFFER
        + """<meta itemprop="priceCurrency" content="USD">
    <meta property="product:price:amount" content="12">
    <meta property="product:price:currency" content="EUR">"""
    )
    res = await read(html, strict=strict)
    assert res["sniper"]["conflicting_fields"] == ["price"]
    assert "records" not in res["sections"] and res["product_hold"]["rows"] == 1


async def test_more_complete_raw_projection_cannot_clear_conflict():
    html = """<script type="application/ld+json">{"@type":"Product","name":"Chair","description":"A chair",
        "sku":"0012","offers":{"price":"12","priceCurrency":"USD","availability":"InStock"}}</script>
        <meta property="product:price:amount" content="88">"""
    fields = ["sku", "price", "availability", "description"]
    res = await read(html, want=fields)
    assert res["sniper"]["selected_source"] != "product_details"
    assert res["sniper"]["conflicting_fields"] == ["price"]
    assert res["product_hold"]["reason"] == "conflicting_fields"
    assert "records" not in res["sections"]
    assert merge([res], {}, fields)["sources_with_all_fields"] == 0


async def test_non_product_table_with_explicit_fields_keeps_rows_on_redirect():
    html = """<table><tr><th>station</th><th>price</th></tr>
    <tr><td>Portland</td><td>11</td></tr><tr><td>Miami</td><td>14</td></tr></table>"""
    res = await read(
        html,
        original="/index?variant=home",
        final="/index",
        want=["station", "price"],
        field_paths={"station": "/station", "price": "/price"},
    )
    assert res["sections"]["records"] == 2 and "product_hold" not in res


async def test_price_table_replays_without_json_extraction_options():
    html = """<table><tr><th>station</th><th>price</th></tr>
    <tr><td>A</td><td>2</td></tr><tr><td>B</td><td>3</td></tr></table>"""
    res = await read(html, want=["station", "price"])
    assert res["sections"]["records"] == 2
    assert (await read_result(res["run_id"], replay=True))["status"] == "unchanged"


async def test_sale_status_available_separately_from_the_merchant_stock_code():
    html = """<script type="application/ld+json">{"@type":"Product","name":"Amp","sku":"Z0001",
        "offers":{"price":"105","priceCurrency":"EUR","availability":"OutOfStock"}}</script>
        <main><h1>Amp</h1><span class="product-price">€105</span>
        <span class="definitively_unavailable_eol">Non più acquistabile</span></main>"""
    data = await read(html, want=["sku", "sale_status", "availability", "price"])
    assert data["preview"]["records"] == [
        {"sku": "Z0001", "sale_status": "Discontinued", "availability": "OutOfStock"}
    ]
    assert data["sniper"]["offer_context"]["sale_status"] == "Discontinued"
    assert data["sniper"]["missing_fields"] == ["price"]
    assert (await read_result(data["run_id"], replay=True))["status"] == "unchanged"


@pytest.mark.parametrize(
    ("original", "final"),
    [
        ("/speaker/chalk/p12345", "/speaker/chalk/p12345/"),
        ("/category/speaker", "/speaker"),
        ("/speaker/rosé/p12345", ""),
        ("/shop/café/rosé/p12345", "/caf%C3%A9/ros%C3%A9/p12345"),
        ("/speaker/red%2Fblue/p12345", "/speaker/red%2fblue/p12345"),
    ],
)
async def test_redirect_keeps_selected_path(original, final):
    result = await read(OFFER, original=original, final=final)
    assert result["sections"]["records"] == 1 and "product_hold" not in result


@pytest.mark.parametrize(
    ("final", "issue"),
    [
        ("/speaker/blue/p12345", "variant_changed"),
        ("/speaker/p12345", "variant_unverified"),
        ("/speaker/chalk/p12345", None),
    ],
)
async def test_choice_after_category_prefix_removed(final, issue):
    result = await read(OFFER, original="/collection/speaker/chalk/p12345", final=final)
    assert result["sniper"].get("identity_issue") == issue
    if issue:
        assert result["product_hold"]["rows"] == result["sections"]["review_records"] == 1
        assert "records" not in result["sections"]
    else:
        assert result["sections"]["records"] == 1 and "product_hold" not in result
    assert (await read_result(result["run_id"], replay=True))["status"] == "unchanged"
