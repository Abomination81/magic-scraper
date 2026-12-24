"""A variant must own the amount and stock state, even without a cart form."""

import json

import pytest
from bs4 import BeautifulSoup
from test_offer_context import offer
from test_product_release import read

from magic_scraper import keychain_results
from magic_scraper.keychain import read_result
from magic_scraper.offer_review import OfferReference
from magic_scraper.product_offers import matching_offer, visible_price_text


def group():
    return {
        "@type": "ProductGroup",
        "name": "Jacket",
        "hasVariant": [
            {
                "@type": "Product",
                "sku": f"J-{n}",
                "offers": {
                    "url": f"/jacket?variant={n}",
                    "price": 100 + n,
                    "priceCurrency": "USD",
                    "availability": stock,
                },
            }
            for n, stock in [(11, "InStock"), (12, "PreOrder")]
        ],
    }


def test_same_origin_unique_offer_url_selects_variant():
    row, _, _ = offer(group(), url="https://shop.test/jacket?variant=12")
    assert row == {"sku": "J-12", "price": "112", "availability": "PreOrder"}


@pytest.mark.parametrize(
    "other",
    [
        {"sku": "J-11"},
        {"url": "https://other.test/jacket?variant=12"},
        {"@id": "/jacket?variant=11"},
        {"offers": {"price": 110, "url": "/jacket?variant=12&variant=11"}},
        {"offers": {"url": "/jacket?variant=12", "sku": "J-XX", "price": 110}},
        {"offers": {"price": 110, "url": "//other.test/jacket?variant=12"}},
        {"offers": {"price": 110, "url": "/jacket?variant=11"}},
    ],
)
def test_inconsistent_siblings_never_select_a_price(other):
    data = group()
    data["hasVariant"][1].update(other)
    row, _, _ = offer(data, url="https://shop.test/jacket?variant=12")
    assert "price" not in row and "availability" not in row


@pytest.mark.parametrize("query", ["", "?variant=11&variant=12", "?variant=12&seller=1", "?variant=13"])
def test_ambiguous_selection_does_not_inherit_a_variant(query):
    row, _, _ = offer(group(), url="https://shop.test/jacket" + query)
    assert "price" not in row and "sku" not in row


ITEM = '<div itemscope itemtype="https://schema.org/Product" itemref="more"><div itemprop="offers"><meta itemprop="price" content="99"><link itemprop="availability" href="https://schema.org/InStock"></div></div>'
EXTRA = '<div itemscope itemtype="https://schema.org/Product" id="more"><meta itemprop="sku" content="OTHER"></div>'


def test_referenced_siblings_do_not_supply_identifier():
    row, _, _ = offer(None, ITEM + EXTRA)
    assert row == {"price": "99", "availability": "InStock"}


@pytest.mark.parametrize(
    "others",
    [
        EXTRA + EXTRA,
        EXTRA.replace("more", "else"),
        EXTRA.replace("</div>", '<meta itemprop="price" content="2"></div>'),
    ],
)
def test_competing_sibling_cannot_establish_root(others):
    row, _, _ = offer(None, ITEM + others)
    assert not row


def test_failed_selection_never_uses_a_sibling_path_only():
    data = group()
    data["hasVariant"][0]["url"] = "/jacket?variant=11"
    data["hasVariant"][1]["offers"]["sku"] = "wrong"
    row, _, _ = offer(data, url="https://shop.test/jacket?variant=12")
    assert not row


@pytest.mark.parametrize("related", ["<span class='sku' itemprop='sku'>A7</span>", "<p>SKU: A7</p>"])
def test_referenced_sibling_cannot_supply_visible_sku(related):
    row, _, _ = offer(None, ITEM + EXTRA.replace('<meta itemprop="sku" content="OTHER">', related))
    assert row == {"price": "99", "availability": "InStock"}


PANEL = """<product-price selected="22"><div>£12.00</div>
<product-variant id="22" price="10.00" taxable="true"></product-variant></product-price>"""


def multi():
    return {
        "@type": "Product",
        "name": "Lamp",
        "sku": "L-2",
        "offers": [
            {
                "sku": "L-1",
                "url": "/lamp?variant=11",
                "price": "6",
                "priceCurrency": "GBP",
                "availability": "InStock",
            },
            {
                "sku": "L-2",
                "url": "/lamp?variant=22",
                "price": "12",
                "priceCurrency": "GBP",
                "availability": "OutOfStock",
            },
        ],
    }


def test_selected_price_with_distinct_attribute_is_not_mixed_with_sibling():
    row, report, _ = offer(multi(), PANEL, "https://shop.test/lamp")
    assert row == {"sku": "L-2", "price": "12", "availability": "OutOfStock"}
    assert report["offer_context"]["variant_price"] == dict(
        id="22", displayed="12", currency="GBP", attribute="10.00"
    )
    assert report["offer_scope"]["price"] == "listed"


@pytest.mark.parametrize(
    "panel,query",
    [
        (PANEL + PANEL, ""),
        (PANEL.replace("£12", "£22"), ""),
        (PANEL.replace("£", "€"), ""),
        (PANEL.replace('id="22"', 'id="11"'), ""),
        (PANEL, "?variant=11"),
    ],
)
def test_unverified_amount_never_binds_to_an_offer(panel, query):
    _, report, _ = offer(multi(), panel, "https://shop.test/lamp" + query)
    assert "variant_price" not in report.get("offer_context", {})


@pytest.mark.parametrize("side,expected", [("purchase", True), ("related", False)])
def test_visible_purchase_owns_the_price_after_hidden_search(side, expected):
    html = (
        "<main hidden><div>Search</div></main><main><h1>Lamp</h1>"
        f'<aside class="{side}"><div id="buy_box">{PANEL}</div></aside></main>'
    )
    _, report, _ = offer(multi(), html, "https://shop.test/lamp")
    assert ("variant_price" in report.get("offer_context", {})) is expected


OTHER_PICKER = '<script type="application/json" data-selected-variant>{"id":11,"sku":"L-1"}</script>'
SAME_PICKER = '<script type="application/json" data-selected-variant>{"id":"22","sku":"L-2"}</script>'
HIDDEN_PANEL = PANEL.replace("£12.00", "<span hidden>£12.00</span>")


@pytest.mark.parametrize("query", ["", "?variant=22"])
@pytest.mark.parametrize(
    "picker",
    [
        OTHER_PICKER,
        OTHER_PICKER.replace(',"sku":"L-1"', ""),
        SAME_PICKER.replace("L-2", "L-1"),
        SAME_PICKER + OTHER_PICKER,
        SAME_PICKER * 20 + OTHER_PICKER,
        '<div class="product-info__variant-picker"><variant-picker>'
        + OTHER_PICKER.replace("data-selected-variant", "data-variant")
        + "</variant-picker></div>",
    ],
)
def test_panel_requires_agreement_with_each_primary_picker(picker, query):
    row, report, sections = offer(multi(), PANEL + picker, "https://shop.test/lamp" + query)
    assert "variant_price" not in report.get("offer_context", {})
    assert "price" not in row
    assert sections["product_evidence"][0]["selected_variant_ids"]
    assert report["offer_scope"]["price"] == "multiple_offers"


@pytest.mark.parametrize(
    "extra",
    [
        SAME_PICKER,
        f"<div hidden>{OTHER_PICKER}</div>",
        f'<div class="d-none">{OTHER_PICKER}</div>',
        f"<quick-buy-drawer>{OTHER_PICKER}</quick-buy-drawer>",
        f"<aside>{OTHER_PICKER}</aside>",
        f'<div class="related-products">{OTHER_PICKER}</div>',
        OTHER_PICKER.replace('"id":11', '"id":null'),
    ],
)
def test_repeated_or_secondary_picker_does_not_dispute_panel(extra):
    row, report, sections = offer(multi(), SAME_PICKER + PANEL + extra, "https://shop.test/lamp")
    assert row == {"sku": "L-2", "price": "12", "availability": "OutOfStock"}
    assert report["offer_context"]["variant_price"]["id"] == "22"
    assert "conflicts" not in sections["product_evidence"][0]


@pytest.mark.parametrize(
    "label",
    [
        "<span hidden>£12.00</span>",
        '£<span aria-hidden="true"><b>12.00</b></span>',
        '<b style="display: none !important">£</b>12.00',
        '<span style="visibility: hidden">£12.00</span>',
        '<span class="visually-hidden">£12.00</span>',
        '<span aria-hidden="TRUE">£12.00</span>',
        "<del>£12.00</del>",
        "<template>£12.00</template>",
    ],
)
def test_hidden_amount_or_currency_cannot_identify_variant(label):
    row, report, _ = offer(multi(), PANEL.replace("£12.00", label), "https://shop.test/lamp")
    assert "variant_price" not in report.get("offer_context", {})
    assert "price" not in row
    assert report["offer_scope"]["price"] == "multiple_offers"


@pytest.mark.parametrize("css", ["current-price", "offer-price", "sale-price"])
def test_generic_price_selector_cannot_recover_hidden_panel_amount(css):
    panel = HIDDEN_PANEL.replace("<div>", f'<div class="{css}">')
    row, report, _ = offer(multi(), panel, "https://shop.test/lamp")
    assert "price" not in row
    assert report["offer_scope"]["price"] == "multiple_offers"


@pytest.mark.parametrize(
    "panel",
    [
        HIDDEN_PANEL.replace("<product-price", '<product-price class="current-price"'),
        HIDDEN_PANEL.replace("<div>", '<div data-sale-price="12">'),
    ],
)
def test_panel_price_attributes_cannot_replace_visible_digits(panel):
    row, report, _ = offer(multi(), panel, "https://shop.test/lamp")
    assert "price" not in row
    assert report["offer_scope"]["price"] == "multiple_offers"


def test_purchase_aside_uses_visible_price_and_its_own_picker():
    label = "<span hidden>£6</span><span>£</span><strong>12.00</strong>"
    panel = PANEL.replace("£12.00", label)
    html = f'<aside class="purchase"><div id="buy_box">{panel}{SAME_PICKER}</div></aside>'
    row, report, _ = offer(multi(), html, "https://shop.test/lamp")
    assert row == {"sku": "L-2", "price": "12", "availability": "OutOfStock"}
    assert report["offer_context"]["variant_price"]["displayed"] == "12"
    _, report, _ = offer(multi(), html.replace(SAME_PICKER, OTHER_PICKER), "https://shop.test/lamp")
    assert "variant_price" not in report.get("offer_context", {})


@pytest.mark.parametrize("css", ["current-price", "price-is", "offer-price", "sale-price"])
@pytest.mark.parametrize("panel", [HIDDEN_PANEL, PANEL.replace('id="22"', 'id="11"')])
def test_enclosing_price_cannot_claim_selected_panel_text(css, panel):
    markup = f'<div class="{css}">{panel}</div>'
    row, report, sections = offer(multi(), markup, "https://shop.test/lamp")
    assert "price" not in row
    assert "price" not in sections["product_evidence"][0]["observations"]
    assert "variant_price" not in report.get("offer_context", {})
    assert report["offer_scope"]["price"] == "multiple_offers"


@pytest.mark.parametrize(
    "markup",
    [
        '<div class="current-price"><span hidden>£12</span></div>',
        '<div class="price-is"><span class="d-none"><b>£12</b></span></div>',
        '<div class="sale-price"><sup><b aria-hidden="true">£12</b></sup></div>',
        '<div class="offer-price"><span style="display:none">£12</span></div>',
        '<div data-price-type="finalPrice" class="sr-only">£12</div>',
        '<div data-sale-price="12">' + HIDDEN_PANEL + "</div>",
        PANEL.replace("£12.00", "From £12"),
    ],
)
def test_hidden_or_panel_amount_cannot_disambiguate_generic_offers(markup):
    scope = BeautifulSoup(markup, "html.parser")
    assert not matching_offer(scope, multi()["offers"], "GBP")


def test_generic_wrapper_keeps_its_own_amount_and_nested_raised_cents():
    markup = f'<div class="current-price">£6<sup><b>00</b><i hidden>99</i></sup>{PANEL}</div>'
    scope = BeautifulSoup(markup, "html.parser")
    assert visible_price_text(scope.div) == "£6.00"
    assert matching_offer(scope, multi()["offers"], "GBP")["price"] == "6.00"


def test_unmatched_raised_cents_cannot_fall_back_to_whole_amount():
    label = '<div class="sale-price">£12<sup><i>0</i><b>5</b></sup></div>'
    scope = BeautifulSoup(label, "html.parser")
    assert visible_price_text(scope.div) == "£12.05"
    assert not matching_offer(scope, multi()["offers"], "GBP")


def test_selected_panel_owns_visible_raised_cents_inside_generic_wrapper():
    panel = PANEL.replace("£12.00", "£12<sup><b>00</b></sup>")
    html = f'<div class="current-price">{panel}</div>'
    row, report, _ = offer(multi(), html, "https://shop.test/lamp")
    assert row == {"sku": "L-2", "price": "12", "availability": "OutOfStock"}
    assert report["offer_context"]["variant_price"]["displayed"] == "12"


def test_matching_sku_and_variant_can_own_split_price():
    label = '£<b data-offer-sku="L-2" data-variant-id="22">12.00</b>'
    row, report, _ = offer(multi(), PANEL.replace("£12.00", label), "https://shop.test/lamp")
    assert row == {"sku": "L-2", "price": "12", "availability": "OutOfStock"}
    assert report["offer_context"]["variant_price"]["id"] == "22"


@pytest.mark.parametrize(
    "markup",
    [
        '<div class="sale-price">£12<small data-offer-sku="L-1">Save 10%</small></div>',
        '<section data-offer-sku="L-1"><p>From £12</p></section>',
        '<div class="current-price">£<b data-offer-asin="L-1">12</b></div>',
    ],
)
def test_generic_price_fallbacks_require_the_same_owner(markup):
    def match(html):
        return matching_offer(BeautifulSoup(html, "html.parser"), multi()["offers"], "GBP", sku="L-2")

    assert not match(markup)
    assert match(markup.replace("L-1", "L-2"))["price"] == "12"


def test_foreign_member_price_cannot_qualify_a_public_price():
    html = '<div class="current-price">£12</div><div class="member-price" data-offer-sku="L-1">£6</div>'
    result = matching_offer(BeautifulSoup(html, "html.parser"), multi()["offers"], "GBP", sku="L-2")
    assert result == {"price": "12", "price_currency": "GBP", "price_basis": "displayed_offer"}


@pytest.mark.parametrize(
    "markup",
    [
        PANEL + OTHER_PICKER,
        HIDDEN_PANEL,
        f'<div class="current-price">{HIDDEN_PANEL}</div>',
        PANEL.replace("<product-price", '<product-price data-offer-sku="L-1"'),
        '<div class="current-price" data-offer-sku="L-1">£12</div>',
        PANEL.replace("£12.00", '£<b data-variant-id="11">12.00</b>'),
        PANEL.replace("<product-variant", '<product-variant data-offer-sku="L-1"'),
    ],
)
async def test_unverified_panel_cannot_confirm_merchant_price_or_stock(markup, monkeypatch, tmp_path):
    monkeypatch.setattr(keychain_results, "ROOT", tmp_path / "results")
    html = f'<script type="application/ld+json">{json.dumps(multi())}</script><main>{markup}</main>'
    result = await read(html, original="/lamp", want=["sku", "price", "availability"])
    facts = (await read_result(result["run_id"], "product_evidence"))["rows"][0]
    assert "variant_price" not in facts
    assert "price" not in facts["observations"]
    if OTHER_PICKER in markup:
        assert result["product_hold"]["reason"] == "conflicting_fields"
        assert "records" not in result["sections"]
    ref = OfferReference(
        run_id=result["run_id"],
        snapshot_sha256=result["replay"]["snapshot_sha256"],
        source="merchant_feed",
        judgment="same",
        sku="L-2",
        price="12",
        currency="GBP",
        availability="OutOfStock",
    )
    review = await read_result(ref.run_id, product_reference=ref)
    assert review["status"] == "unknown"
    assert review["fields"]["price"] == review["fields"]["availability"] == "unknown"
    assert (await read_result(ref.run_id, replay=True))["status"] == "unchanged"
