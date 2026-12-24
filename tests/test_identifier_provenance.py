"""Identifier evidence stays separate from the projected offer."""

import pytest

from magic_scraper.page_extract import extract_html, selectors
from magic_scraper.page_sniper import apply_sniper_schema, parse_want_schema


ASIN = "B012345678"
URL = f"https://www.amazon.test/dp/{ASIN}"
CANONICAL = f'<link rel="canonical" href="/lamp/dp/{ASIN}">'
TITLE = f"""<div id="title_feature_div" data-csa-c-asin="{ASIN}">
    <h1><span id="productTitle">Lamp</span></h1></div>"""
CART = f"""<div id="buybox"><form id="addToCart">
    <input type="hidden" name="ASIN" value="{ASIN}"></form></div>"""


def offer(url=URL, body="", head=""):
    page = extract_html(
        f"""<html><head>{head}</head><body><main>{body}
        <div class="product-price">12.50</div><div id="availability">Out of stock</div>
        </main></body></html>""",
        url,
        selectors("", {}, ""),
    )
    want = parse_want_schema(["sku", "price", "availability"])
    report = apply_sniper_schema(page.sections, want, method=page.method, kind=page.kind)
    sku = page.sections["product_details"][0]["sku"]
    assert page.sections["records"] == [{"sku": sku, "price": "12.50", "availability": "OutOfStock"}]
    assert "sku_basis" not in page.sections["product_details"][0]
    return sku, page.sections["product_evidence"][0], report


@pytest.mark.parametrize(
    "url,code,basis",
    [
        (URL, ASIN, "amazon_asin_url"),
        (f"https://amazon.de/gp/product/{ASIN}/ref=abc", ASIN, "amazon_asin_url"),
        ("https://www.ebay.test/itm/lamp/123456789012", "123456789012", "ebay_item_url"),
        ("https://sfbay.craigslist.org/sfc/1234567890.html", "1234567890", "craigslist_post_url"),
    ],
)
def test_path_is_one_url_observation(url, code, basis):
    sku, facts, report = offer(url)
    assert sku == code
    assert facts["observations"]["sku"] == {"page_url": code}
    assert report["field_sources"]["sku"] == "page_url"
    assert report["field_basis"]["sku"] == basis
    assert report["source_counts"]["sku"] == 1


def test_matching_catalog_markers_confirm_the_same_asin_without_a_variant_change():
    sku, facts, report = offer(URL, TITLE + CART, CANONICAL)
    assert sku == ASIN
    assert facts["observations"]["sku"] == dict.fromkeys(
        ("page_url", "title_attribute", "canonical", "cart_form"), ASIN
    )
    assert report["field_basis"]["sku"] == "amazon_asin_confirmed"
    assert report["source_counts"]["sku"] == 4
    assert "requested_asin" not in facts and "selected_asin" not in facts
    assert "conflicting_fields" not in report


def test_matching_structured_sku_corroborates_the_path():
    _, facts, report = offer(head=f'<meta property="product:sku" content="{ASIN}">')
    assert facts["observations"]["sku"] == {"page_url": ASIN, "open_graph": ASIN}
    assert report["field_basis"]["sku"] == "amazon_asin_confirmed"


def test_visible_asin_table_confirms_the_path_and_keeps_its_source():
    code = "B0756B4GVG"
    table = f"<table><tr><th>ASIN</th><td>{code}</td></tr></table>"
    sku, facts, report = offer(f"https://www.amazon.com/dp/{code}", table)
    assert sku == code
    assert facts["observations"]["sku"] == {"visible": code, "page_url": code}
    assert report["field_sources"]["sku"] == "visible"
    assert report["field_basis"]["sku"] == "amazon_asin_confirmed"


@pytest.mark.parametrize("label,code", [("SKU", ASIN), ("ASIN", "X987654321")])
def test_confirmation_requires_both_asin_label_and_matching_path(label, code):
    sku, _, report = offer(body=f"<table><tr><th>{label}</th><td>{code}</td></tr></table>")
    assert sku == code
    assert report["field_sources"]["sku"] == "visible"
    assert "sku" not in report.get("field_basis", {})


def test_contradictory_cart_blocks_confirmation_even_with_matching_metadata():
    head = CANONICAL + f'<meta property="product:sku" content="{ASIN}">'
    sku, facts, report = offer(URL, TITLE + CART.replace(ASIN, "X987654321"), head)
    assert sku == facts["requested_asin"] == ASIN
    assert "selected_asin" not in facts
    assert facts["observations"]["sku"] == {"page_url": ASIN, "open_graph": ASIN}
    assert report["field_basis"]["sku"] == "amazon_asin_url"
    assert set(report["conflicting_fields"]) == {"sku", "price", "availability"}


def test_seller_sku_keeps_its_own_source_even_when_it_looks_like_an_asin():
    sku, facts, report = offer(URL, '<span class="sku">S123456789</span>' + TITLE + CART, CANONICAL)
    assert sku == "S123456789"
    assert facts["observations"]["sku"] == {"visible": sku}
    assert report["field_sources"]["sku"] == "visible"
    assert "sku" not in report.get("field_basis", {})
