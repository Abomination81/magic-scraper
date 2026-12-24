"""A reduced product page can retain both primary prices after losing its cart."""

import pytest
from bs4 import BeautifulSoup

from magic_scraper.offer_prices import panel_price


SKU = "A012345678"
OTHER = "B012345678"
URL = f"https://www.amazon.com.be/dp/{SKU}"
CANONICAL = f"https://www.amazon.com.be/-/en/Field-Pack/dp/{SKU}"
TITLE = '<span id="productTitle">Field Pack, Large</span>'
DIGITS = """<span aria-hidden="true"><span class="a-price-symbol">€</span>
    <span class="a-price-whole">42<span class="a-price-decimal">.</span></span>
    <span class="a-price-fraction">75</span></span>"""
PRICE = f"""<span class="a-price aok-align-center apex-pricetopay-value" data-a-color="base">
    <span class="a-offscreen">€42.75</span>{DIGITS}</span>"""
DISPLAY = f"""<div id="corePriceDisplay_desktop_feature_div" data-csa-c-asin="{SKU}">
  <div class="apex-core-price-identifier">
    <span id="apex-pricetopay-accessibility-label" class="aok-offscreen">€42.75 with 25 percent savings</span>
    <span class="apex-savings-percentage" aria-hidden="true">-25%</span>
    {PRICE.replace("€42.75", " ")}
    <span class="a-price a-text-price apex-basisprice-value" data-a-strike="true">
      <span class="a-offscreen">€57.00</span><span aria-hidden="true">€57.00</span>
    </span>
  </div>
</div>"""
OFFER = f"""<div id="corePrice_feature_div" data-csa-c-asin="{SKU}">
  <div data-csa-c-buying-option-type="NEW"><div class="apex-core-price-identifier">{PRICE}</div></div>
</div>"""
PAGE = f"""<html><head><link rel="canonical" href="{CANONICAL}"></head>
<body>{TITLE}{DISPLAY}{OFFER}<div id="availability">In stock</div></body></html>"""


@pytest.mark.parametrize("separator", [".", ","])
def test_matching_panels_use_current_price_without_changing_the_document(separator):
    unrelated = '<div class="coupon">Save €5</div><aside class="recommendations">€17.00</aside>'
    markup = PAGE.replace("</body>", unrelated + "</body>")
    markup = markup.replace("42.75", f"42{separator}75").replace(">.<", f">{separator}<")
    soup = BeautifulSoup(markup, "lxml")
    before = str(soup)
    assert panel_price(soup, URL, SKU) == {"price": "42.75", "price_currency": "EUR"}
    assert str(soup) == before


@pytest.mark.parametrize(
    "markup",
    [
        PAGE.replace(TITLE, ""),
        PAGE.replace(TITLE, TITLE * 2),
        PAGE.replace(CANONICAL, CANONICAL.replace(SKU, OTHER)),
        PAGE.replace(CANONICAL, ""),
        PAGE.replace("www.amazon.com.be", "amazon.fr"),
        PAGE.replace(OFFER, OFFER.replace(SKU, OTHER)),
        PAGE.replace(TITLE, TITLE + f'<div id="twister_feature_div" data-csa-c-asin="{OTHER}"></div>'),
        PAGE.replace(TITLE, TITLE + f'<input type="hidden" name="ASIN" value="{OTHER}">'),
        PAGE.replace(TITLE, TITLE + '<div id="buybox"><form id="addToCart"></form></div>'),
        PAGE.replace(OFFER, ""),
        PAGE.replace(DISPLAY, ""),
        PAGE.replace(OFFER, OFFER * 2),
        PAGE.replace(PRICE, PRICE * 2),
        PAGE.replace(OFFER, OFFER.replace("42", "39")),
        PAGE.replace("€42.75 with", "€57.00 with"),
        PAGE.replace("€42.75</span>", "€39.75</span>"),
        PAGE.replace(" with 25 percent savings", " after coupon"),
        PAGE.replace("apex-pricetopay-value", "apex-basisprice-value"),
        PAGE.replace('data-a-color="base"', 'data-a-strike="true"'),
        PAGE.replace('type="NEW"', 'type="USED"'),
        PAGE.replace("€", "$"),
        PAGE.replace("42.75", "0.00").replace(">42<", ">0<").replace(">75<", ">00<"),
        PAGE.replace(DIGITS, ""),
        PAGE.replace(DIGITS, DIGITS.replace(">75<", ">79<")),
        PAGE.replace('class="a-price-whole"', 'class="a-price-whole" hidden'),
        PAGE.replace('aria-hidden="true"', 'aria-hidden="true" style="display:none"'),
        PAGE.replace('<div id="corePrice_feature_div"', '<div hidden id="corePrice_feature_div"'),
        PAGE.replace('<div id="corePrice_feature_div"', '<div aria-hidden="true" id="corePrice_feature_div"'),
    ],
)
def test_missing_or_conflicting_price_evidence(markup):
    assert panel_price(BeautifulSoup(markup, "lxml"), URL, SKU) == {}


@pytest.mark.parametrize(
    "wrapper",
    [
        'class="aok-hidden"',
        'style="visibility:hidden"',
        'class="recommendations"',
        'id="couponPrice"',
        'class="a-text-price"',
        'style="text-decoration:line-through"',
    ],
)
def test_ineligible_price_context(wrapper):
    markup = PAGE.replace(PRICE, f"<div {wrapper}>{PRICE}</div>")
    assert panel_price(BeautifulSoup(markup, "lxml"), URL, SKU) == {}


@pytest.mark.parametrize(
    "url,sku",
    [
        (URL, None),
        (URL, OTHER),
        (URL.replace(SKU, OTHER), SKU),
        (URL + "?variant=" + OTHER, SKU),
        (URL.replace("dp/", "s?k="), SKU),
        (URL.replace("www.amazon.com.be", "shop.test"), SKU),
        ("https://[", SKU),
    ],
)
def test_require_the_requested_product_page(url, sku):
    markup = PAGE.replace("www.amazon.com.be", "shop.test") if "shop.test" in url else PAGE
    assert panel_price(BeautifulSoup(markup, "lxml"), url, sku) == {}
