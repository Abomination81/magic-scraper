"""A supplied trade item number is an independent identity check, never a price override."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest

from magic_scraper import keychain_results as store
from magic_scraper.keychain import read_result
from magic_scraper.models import DiscoveryRequest
from magic_scraper.offer_review import OfferReference
from magic_scraper.page_scrape import scrape_pages
from magic_scraper.transport import Transport

URL = "https://shop.test/products/coffee"
GTIN = "4006381333931"
SKU = "0009-A"
PRICE = "<span>MSRP</span><span>€120</span>"
SALE = "<span>Sale price</span><span>€89.90</span>"


def markup(*, code=GTIN, old=PRICE, now=SALE, extra="", offer_extra=None, product_extra=None, other=""):
    offer = {
        "@type": "Offer",
        "price": "89.900",
        "priceCurrency": "EUR",
        "availability": "OutOfStock",
        **(offer_extra or {}),
    }
    item = {
        "@type": "Product",
        "name": "Coffee mill",
        "sku": SKU,
        "gtin": code,
        "offers": offer,
        **(product_extra or {}),
    }
    return f"""<html><head><script type="application/ld+json">{json.dumps(item)}</script>
    <meta property="og:price:amount" content="120.00">
    <meta property="og:price:currency" content="EUR">{other}</head>
    <body><main><section><h1>Coffee mill</h1><div class="on-sale"><div>{old}</div><div>{now}</div></div>
    <p>SKU: {SKU}</p><p>EAN: {code}</p>{extra}</section></main></body></html>"""


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "ROOT", tmp_path / "saved")


async def read(html, *, expected=GTIN, want=None, **options):
    def respond(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, html=html)

    request = DiscoveryRequest(url=URL, browser="off", allow_private=True, delay=0, max_pages=1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        tr = Transport(request, client=client)
        tr.public_address = AsyncMock(return_value=True)
        return await scrape_pages(
            request,
            transport=tr,
            use_memory=False,
            want=want or ["price", "sku", "availability"],
            capture_replay=True,
            expected_gtin=expected,
            **options,
        )


async def test_exact_independent_code_and_labeled_reference_price():
    original = await read(markup(), expected="")
    assert original["product_hold"]["reason"] == "conflicting_fields"
    res = await read(markup())
    assert res["sniper"]["gtin_check"] == "verified" and "product_hold" not in res
    assert res["preview"]["records"] == [{"sku": SKU, "price": "89.900", "availability": "OutOfStock"}]
    facts = (await read_result(res["run_id"], "product_evidence", verify_full=True))["rows"][0]
    assert facts["observations"]["reference_price"]["open_graph"] == "120.00"
    assert facts["observations"]["price"]["json_ld"] == "89.900"
    assert "open_graph" not in facts["observations"]["price"]
    assert res["sniper"]["source_counts"]["price"] == 2
    assert (await read_result(res["run_id"], replay=True))["status"] == "unchanged"


@pytest.mark.parametrize(
    "code",
    ["4006381333932", "0000000000000", "123", "４００６３８１３３３９３１", " 4006381333931", 4006381333931],
)
async def test_bad_gtin_rejected_before_network(code):
    with pytest.raises(ValueError, match="GTIN"):
        await read(markup(), expected=code)


@pytest.mark.parametrize("code", ["96385074", "036000291452", "4006381333931", "10012345000017"])
async def test_check_digit_and_exact_width(code):
    res = await read(markup(code=code), expected=code)
    assert res["sniper"]["gtin_check"] == "verified"


@pytest.mark.parametrize("wrong", ["5901234123457", "04006381333931", "", "4006381333932"])
async def test_wrong_or_unverified_code_withholds_even_without_price_conflict(wrong):
    res = await read(markup(code=wrong).replace('content="120.00"', 'content="89.90"'), want=["price"])
    assert "records" not in res["sections"] and res["sections"]["review_records"] == 1
    assert res["sniper"]["identity_issue"] in ("gtin_mismatch", "gtin_unverified")
    assert (await read_result(res["run_id"], replay=True))["status"] == "unchanged"


@pytest.mark.parametrize(
    "args",
    [
        {"old": PRICE.replace("120", "119")},
        {"old": PRICE.replace("MSRP", "Our price")},
        {"now": SALE.replace("89.90", "79.90")},
        {"now": SALE.replace("€", "$")},
        {"now": SALE.replace("Sale price", "Shipping")},
        {"now": SALE.replace("<span>€", "<span hidden>€")},
        {
            "extra": '<aside><div class="on-sale"><div>'
            + PRICE
            + "</div><div>"
            + SALE
            + "</div></div></aside>",
            "now": "",
        },
        {"extra": '<div class="on-sale"><div>' + PRICE + "</div><div>" + SALE + "</div></div>"},
        {"offer_extra": {"gtin": "5901234123457"}},
        {"product_extra": {"gtin13": "5901234123457"}},
        {"offer_extra": {"sku": "OTHER"}},
        {"other": '<meta property="product:price:amount" content="120.00">'},
        {"offer_extra": {"priceValidUntil": "2001-03-21"}},
    ],
)
async def test_unresolved_offer_stays_held(args):
    res = await read(markup(**args))
    assert "records" not in res["sections"] and res["sections"]["review_records"] == 1
    assert (await read_result(res["run_id"], replay=True))["status"] == "unchanged"


async def test_raw_nonproduct_rows_do_not_evade_gtin_gate():
    res = await read("<table><tr><th>price</th></tr><tr><td>31</td></tr></table>", want=["price"])
    assert not res["sections"].get("records")


async def test_independent_code_does_not_override_strict_stock_checks():
    result = await read(markup(), strict=True)
    assert result["strict"]["single_source_fields"] == ["availability"]
    assert result["strict"]["released_rows"] == 0
    assert (await read_result(result["run_id"], replay=True))["status"] == "unchanged"


@pytest.mark.parametrize(
    "extra", ['<span itemprop="gtin13">5901234123457</span>', "<p>EAN: 5901234123457</p>"]
)
async def test_visible_barcode_contradiction_cannot_confirm_identity(extra):
    result = await read(markup(extra=extra))
    assert result["sniper"]["gtin_check"] == "unverified" and "records" not in result["sections"]


@pytest.mark.parametrize(
    "params", [{"row": "li", "fields": {"price": "span"}}, {"field_paths": {"price": "/amount"}}]
)
async def test_incompatible_gtin_requests_rejected(params):
    with pytest.raises(ValueError, match="GTIN"):
        await read(markup(), **params)


async def test_review_gate_keeps_unconfirmed_export_closed(tmp_path):
    res = await read(markup(), expected="5901234123457")
    out = tmp_path / "export"
    with pytest.raises(ValueError, match="review required"):
        await read_result(res["run_id"], output_dir=str(out))
    assert not out.exists()


@pytest.mark.parametrize(
    "old,now",
    [
        (PRICE, SALE.replace("€89.90", "<b hidden>€89.90</b>")),
        (PRICE, SALE.replace("89.90", '<i class="d-none"><b>89.90</b></i>')),
        (PRICE, SALE.replace("€", '<b aria-hidden="true">€</b>')),
        (PRICE, SALE.replace("€89.90", '<span class="visually-hidden">€89.90</span>')),
        (PRICE.replace("120", '<span style="visibility:hidden">120</span>'), SALE),
        (PRICE.replace("€", '<b class="sr-only">€</b>'), SALE),
        (PRICE.replace("€120", "<del>€120</del>"), SALE),
        (PRICE.replace("MSRP", "<!--MSRP-->"), SALE),
    ],
)
async def test_unseen_prices_leave_gtin_price_conflict_unresolved(old, now):
    await _assert_unresolved_price(markup(old=old, now=now))


@pytest.mark.parametrize(
    "html",
    [
        markup().replace('class="on-sale"', 'class="on-sale" data-offer-sku="OTHER"'),
        markup(now=SALE.replace("€89.90", '<b data-sku="OTHER">€89.90</b>')),
        markup(old=PRICE.replace("<span>MSRP", '<span data-offer-sku="OTHER">MSRP')),
    ],
    ids=["sale-block", "sale-amount", "reference-label"],
)
async def test_foreign_prices_leave_gtin_price_conflict_unresolved(html):
    await _assert_unresolved_price(html)


async def _assert_unresolved_price(html):
    result = await read(html)
    assert result["sniper"]["gtin_check"] == "verified"
    assert result["product_hold"]["reason"] == "conflicting_fields"
    assert "records" not in result["sections"]
    facts = (await read_result(result["run_id"], "product_evidence"))["rows"][0]
    assert facts["conflicts"] == ["price"]
    assert "labeled_prices" not in facts
    assert facts["observations"]["price"]["open_graph"] == "120.00"
    ref = OfferReference(
        run_id=result["run_id"],
        snapshot_sha256=result["replay"]["snapshot_sha256"],
        source="merchant_feed",
        judgment="same",
        gtin=GTIN.zfill(14),
        sku=SKU,
        price="89.90",
        currency="EUR",
        availability="OutOfStock",
    )
    review = await read_result(ref.run_id, product_reference=ref)
    assert review["status"] == review["fields"]["price"] == "unknown"
    assert (await read_result(ref.run_id, replay=True))["status"] == "unchanged"


async def test_bound_variant_price_cannot_double_as_a_gtin_sale_label():
    panel = (
        '<product-price selected="22"><div>€89.90</div>'
        '<product-variant id="22" price="89.90"></product-variant></product-price>'
    )
    html = markup(
        now=SALE.replace("€89.90", panel),
        offer_extra={"sku": SKU, "url": "/products/coffee?variant=22"},
    )
    result = await read(html)
    assert result["sniper"]["gtin_check"] == "verified"
    assert result["product_hold"]["reason"] == "conflicting_fields"
    assert "records" not in result["sections"]
    facts = (await read_result(result["run_id"], "product_evidence"))["rows"][0]
    assert facts["variant_price"]["displayed"] == "89.900"
    assert facts["conflicts"] == ["price"]
    assert "labeled_prices" not in facts
    assert facts["observations"]["price"]["open_graph"] == "120.00"
    assert (await read_result(result["run_id"], replay=True))["status"] == "unchanged"


@pytest.mark.parametrize("owner", ["", f' data-offer-sku="{SKU}"'])
async def test_accessible_sale_label_and_visible_split_prices_resolve_conflict(owner):
    old = PRICE.replace("€120", "<b>120</b><i>€</i><span hidden>99</span>")
    now = '<span class="visually-hidden">Preço de saldo</span><span>€89<sup><b>90</b></sup></span>'
    html = markup(old=old, now=now).replace('class="on-sale"', f'class="on-sale"{owner}')
    result = await read(html)
    assert result["preview"]["records"] == [{"sku": SKU, "price": "89.900", "availability": "OutOfStock"}]
    facts = (await read_result(result["run_id"], "product_evidence"))["rows"][0]
    assert facts["basis"]["price"] == "verified_sale"
    assert facts["observations"]["reference_price"]["visible"] == "120.00"
