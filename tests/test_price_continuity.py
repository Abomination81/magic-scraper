"""Only recover a missing price when the page confirms the displayed offer."""

import json

import pytest
from bs4 import BeautifulSoup

from magic_scraper.offer_prices import displayed_item_price
from magic_scraper.page_extract import extract_page, selectors
from magic_scraper.page_sniper import apply_sniper_schema, parse_want_schema


def extract(markup, url="https://shop.test/product"):
    page = extract_page(
        f"<html><body>{markup}</body></html>", url, {"content-type": "text/html"}, selectors("", {}, "")
    )
    apply_sniper_schema(
        page.sections, parse_want_schema(["sku", "price", "availability"]), method=page.method, kind=page.kind
    )
    return (
        page.sections["records"][0],
        page.sections["product_details"][0],
        page.sections["product_evidence"][0],
    )


MARKET = "https://www.amazon.test/dp/A012345678"
BUYBOX = """
<div id="buybox"><form id="addToCart" action="/cart/add-to-cart">
  <input type="hidden" name="items[0.base][asin]" value="A012345678">
  <input type="hidden" name="items[0.base][customerVisiblePrice][amount]" value="42.87534">
  <input type="hidden" name="items[0.base][customerVisiblePrice][displayString]" value="USD 42.88">
  <input type="hidden" name="items[0.base][customerVisiblePrice][currencyCode]" value="USD">
  <div id="corePrice_feature_div" data-csa-c-asin="A012345678">
    <span class="a-price apex-pricetopay-value"><span class="a-offscreen">USD42.88</span>
      <span aria-hidden="true">USD<span>42.</span><span>88</span></span></span>
    <span class="a-price a-text-price"><span class="a-offscreen">USD65.40</span></span>
  </div>
  <div class="delivery">USD 8.50</div>
</form></div>
"""


def test_buybox_uses_displayed_currency_and_rounded_customer_amount():
    row, detail, evidence = extract(BUYBOX, MARKET)
    assert row == {"sku": "A012345678", "price": "42.88"}
    assert detail["price_currency"] == "USD"
    assert evidence["observations"]["price"] == {"cart_form": "42.88", "visible": "42.88"}


@pytest.mark.parametrize(
    "markup",
    [
        BUYBOX.replace('value="A012345678"', 'value="B012345678"'),
        BUYBOX.replace('data-csa-c-asin="A012345678"', 'data-csa-c-asin="B012345678"'),
        BUYBOX.replace("USD42.88", "USD40.00"),
        BUYBOX.replace("USD42.88", "GBP42.88"),
        BUYBOX.replace("apex-pricetopay-value", "apex-basisprice-value"),
        BUYBOX.replace('<div id="corePrice_feature_div"', '<div hidden id="corePrice_feature_div"'),
        '<div id="availability">Currently unavailable</div><div class="carousel">' + BUYBOX + "</div>",
    ],
)
def test_no_price_from_an_unconfirmed_or_unrelated_buybox(markup):
    row, detail, _ = extract(markup, MARKET)
    assert "price" not in row and "price_currency" not in detail


OTHER_SELLERS = """
<a href="/gp/offer-listing/A012345678/"><span>Other sellers from</span><span>USD 30.00</span></a>
"""
USED = """
<div id="buybox"><form id="addToCart">
  <input name="items[0.base][asin]" value="A012345678">
  <input name="items[0.base][customerVisiblePrice][displayString]" value="USD 27.45">
  <input name="items[0.base][customerVisiblePrice][currencyCode]" value="USD">
  <div id="usedOnlyBuybox">
    <div id="usedBuySection">Buy Used
      <span class="offer-price">USD&nbsp;27.45</span><span class="offer-price"></span>
    </div>
    <input name="items[0.base][asin]" value="A012345678">
  </div>
</form></div>
<div id="apex_desktop">
  <div id="corePriceDisplay_desktop_feature_div" data-csa-c-asin="A012345678">
    <span id="apex-pricetopay-accessibility-label">USD 27.45</span>
  </div>
</div>
"""


@pytest.mark.parametrize("markup,price", [(USED, "27.45"), (BUYBOX, "42.88")])
def test_featured_offer_precedes_other_sellers_regardless_of_price(markup, price):
    row, detail, evidence = extract(OTHER_SELLERS + markup, MARKET)
    assert row["price"] == price and detail["price_currency"] == "USD"
    assert evidence["basis"]["price"] == "featured_offer"
    assert evidence["observations"]["price"] == {"cart_form": price, "visible": price}
    assert "conflicts" not in evidence


@pytest.mark.parametrize(
    "markup",
    [
        USED.replace('value="A012345678"', 'value="B012345678"', 1),
        USED.replace('data-csa-c-asin="A012345678"', 'data-csa-c-asin="B012345678"'),
        USED.replace("USD&nbsp;27.45", "USD 28.45"),
        USED.replace(">USD 27.45</span>", ">GBP 27.45</span>"),
        USED.replace('class="offer-price"></span>', 'class="offer-price">USD 29.00</span>'),
        USED.replace('id="usedBuySection"', 'id="usedBuySection" hidden'),
        USED.replace('id="apex_desktop"', 'id="apex_desktop" hidden'),
    ],
)
def test_unconfirmed_used_offer_does_not_replace_linked_offer(markup):
    row, detail, evidence = extract(markup + OTHER_SELLERS, MARKET)
    assert row["price"] == "30.00" and "price_currency" not in detail
    assert evidence["basis"]["price"] == "linked_offer"
    assert "cart_form" not in evidence["observations"]["price"]


PRODUCT = {
    "@type": "Product",
    "sku": "DESK42",
    "offers": [{"price": n, "priceCurrency": "CLP"} for n in (180000, 140000, 120000)],
}
PANEL = """
<div data-cnstrc-product-detail="true" data-cnstrc-item-id="DESK42" data-cnstrc-item-price="140000">
  <div data-cnstrc-item-price="140000">
    <h2 class="card-price">$120.000</h2>
    <h2>$140.000</h2><span class="line-through">$180.000</span>
  </div>
</div>
"""


def product(markup, data=PRODUCT):
    return extract(f'<script type="application/ld+json">{json.dumps(data)}</script>{markup}')


def test_displayed_product_price_disambiguates_card_and_list_offers():
    row, detail, evidence = product(PANEL)
    assert row == {"sku": "DESK42", "price": "140000"}
    assert detail["price_currency"] == "CLP"
    assert evidence["observations"]["price"] == {"json_ld": "140000", "visible_text": "140000"}


@pytest.mark.parametrize(
    "markup",
    [
        PANEL.replace("DESK42", "DESK43"),
        PANEL.replace("140000", "180000"),
        PANEL.replace("140000", "120000"),
        PANEL.replace("140000", "120000", 1),
        PANEL.replace("$140.000", "€140.000"),
        PANEL.replace("<h2>$140.000", "<h2 hidden>$140.000"),
        PANEL.replace("140000", "99000").replace("$140.000", "$99.000"),
        PANEL + PANEL,
    ],
)
def test_product_marker_needs_one_visible_matching_offer(markup):
    row, detail, _ = product(markup)
    assert "price" not in row and "price_currency" not in detail


def test_discontinued_product_does_not_inherit_comparison_prices():
    data = dict(PRODUCT, offers={"price": "75.00", "priceCurrency": "USD", "availability": "OutOfStock"})
    row, _, evidence = product(
        '<div class="message_negative">This product has been discontinued.</div>'
        '<table><tr><td><span class="price">$85.00</span></td></tr></table>',
        data,
    )
    assert "price" not in row
    assert evidence["price_excluded"] == "discontinued"


def test_displayed_item_price_without_scope():
    assert displayed_item_price(None, "DESK42", "CLP", {"120000", "140000"}) == ""


@pytest.mark.parametrize("bad", [None, "", "invalid", "NaN", "Infinity", "-1", "14.0.00", "1e99999"])
def test_displayed_item_price_rejects_bad_marker_or_competing_price(bad):
    scope = BeautifulSoup(PANEL, "lxml")
    assert displayed_item_price(scope, "DESK42", "CLP", {"140000", bad}) == ""
    for node in scope.select("[data-cnstrc-item-price]"):
        node["data-cnstrc-item-price"] = bad
    assert displayed_item_price(scope, "DESK42", "CLP", {"120000", bad}) == ""
