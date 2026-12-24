"""Primary product identifiers and localized availability from static markup."""

import json

import pytest

from magic_scraper.page_extract import extract_page, selectors


def details(markup, *, path="/item-00123456", **fields):
    item = {"@type": "Product", "name": "Desk", "offers": {"price": "59"}, **fields}
    body = f'<script type="application/ld+json">{json.dumps(item)}</script><main>{markup}</main>'
    page = extract_page(
        body, "https://shop.test" + path, {"content-type": "text/html"}, selectors("", {}, "")
    )
    return page.sections["product_details"][0], page.sections["product_evidence"][0]


FORM = '<form action="/enquiry"><input type="hidden" name="ProductId" value="00123456"></form>'
IMAGE = '<img src="/catalog/00123456/front.jpg">'


def test_form_identifier_requires_product_path_and_image_directory():
    row, facts = details(FORM + IMAGE, mpn="D-42")
    assert row["sku"] == "00123456" and row["mpn"] == "D-42"
    assert facts["sku"] == "product_form"
    assert facts["basis"]["sku"] == "product_form_url_and_image"
    assert facts["observations"]["sku"]["page_url"] == "00123456"
    assert "availability" not in row


@pytest.mark.parametrize(
    "markup",
    [
        IMAGE,
        FORM,
        FORM + '<img src="/catalog/900123456/front.jpg?ref=/00123456/">',
        FORM + '<img src="https://[invalid/00123456/front.jpg">',
        FORM + f"<aside>{IMAGE}</aside>",
        f'<div class="related">{FORM}</div>' + IMAGE,
        FORM + FORM.replace("00123456", "99887766") + IMAGE,
    ],
)
def test_partial_or_ambiguous_identifiers_are_ignored(markup):
    assert "sku" not in details(markup)[0]


def test_form_identifier_never_replaces_an_explicit_sku_or_uses_a_query_match():
    assert details(FORM + IMAGE, sku="STORE-5")[0]["sku"] == "STORE-5"
    assert "sku" not in details(FORM + IMAGE, path="/item-999999?ref=00123456")[0]


PANEL = """<section>
    <div><span>Producto no disponible</span></div>
    <div><h1>Desk</h1><span>SKU <!-- -->A-19</span></div>
    <button>Disponibilidad en tienda</button>
</section>"""


def test_unavailable_banner_is_tied_to_product_heading_and_sku():
    row, facts = details(PANEL, sku="A-19", offers=[{"price": 50}, {"price": 60}])
    assert row["availability"] == "OutOfStock"
    assert facts["basis"]["availability"] == "explicit_unavailable"
    assert facts["observations"]["availability"] == {"visible": "OutOfStock"}


@pytest.mark.parametrize(
    "markup",
    [
        PANEL.replace("Desk", "Chair"),
        PANEL.replace("A-19", "A-190"),
        PANEL.replace("<span>", "<span hidden>", 1),
        PANEL.replace("<div>", '<div class="recommendations">', 1),
        PANEL.replace("Producto no disponible", "Producto no disponible en tienda"),
        PANEL.replace("Producto no disponible", "Producto no disponible <b>en tienda</b>"),
        PANEL.replace("Producto no disponible", "Consulta tiendas con stock"),
    ],
)
def test_unrelated_or_qualified_messages_do_not_establish_stock(markup):
    assert "availability" not in details(markup, sku="A-19")[0]


def test_existing_availability_is_preserved():
    row, facts = details(PANEL, sku="A-19", offers={"price": 59, "availability": "PreOrder"})
    assert row["availability"] == "PreOrder"
    assert facts["availability"] == "json_ld"


def test_matching_edition_price_and_enabled_submit_are_not_inventory():
    markup = """<form id="book-add-to-cart">
        <label><input name="attributes[1]" type="radio" checked>Print and ebook, $59</label>
        <label><input name="attributes[1]" type="radio">Ebook, $29</label>
        <button type="submit" class="add-to-cart">Add to cart</button>
    </form>"""
    row, _ = details(markup, sku="book-combo")
    assert row["order_option"] == "configurable"
    assert "availability" not in row


CANONICAL = '<link rel="canonical" href="/different-size/dp/X123456789">'
TITLE = """<div id="title_feature_div" data-csa-c-asin="X123456789">
    <h1><span id="productTitle">Travel mug, large</span></h1>
</div>"""
CART = """<div id="buybox"><form id="addToCart">
    <input name="ASIN" type="hidden" value="X123456789">
</form></div>"""
SHORTCUT = '<nav><button id="nav-assist-add-to-cart">Add to cart</button></nav>'


def landing_page(markup, canonical=CANONICAL):
    page = extract_page(
        f"<html><head>{canonical}</head><body>{markup}</body></html>",
        "https://www.amazon.test/dp/Y987654321",
        {"content-type": "text/html"},
        selectors("", {}, ""),
    )
    return page.sections["product_details"][0], page.sections["product_evidence"][0]


def test_selected_item_can_differ_from_landing_url_without_establishing_stock():
    delivery = '<div id="availability">Cannot ship to the selected destination.</div>'
    row, facts = landing_page(TITLE + CART + SHORTCUT + delivery)
    assert row == {"sku": "X123456789"}
    assert facts["basis"] == {"sku": "selected_asin"}
    assert facts["observations"]["sku"] == dict.fromkeys(("visible", "canonical", "cart_form"), row["sku"])
    assert "availability" not in facts["observations"]


@pytest.mark.parametrize(
    "canonical,markup",
    [
        ("", TITLE + CART + SHORTCUT),
        (CANONICAL + CANONICAL, TITLE + CART),
        (CANONICAL.replace("/different-size", "https://other.test"), TITLE + CART),
        (CANONICAL, TITLE + CART.replace("X123456789", "X000000000")),
        (CANONICAL, TITLE.replace("X123456789", "X000000000") + CART),
        (CANONICAL, TITLE + CART + CART),
        (CANONICAL, TITLE + f"<aside>{CART}</aside>"),
        (CANONICAL, CART),
    ],
)
def test_unconfirmed_or_conflicting_selection_preserves_url_fallback(canonical, markup):
    row, _ = landing_page(markup, canonical)
    assert row == {"sku": "Y987654321"}


def test_navigation_and_related_purchase_controls_do_not_imply_stock():
    markup = (
        SHORTCUT
        + '<div class="related"><button>Add to cart</button></div>'
        + '<div class="rec-carousel-slide"><button class="add-to-cart">Add</button></div>'
        + '<div role="navigation"><button>Add to cart</button></div>'
    )
    row, _ = landing_page(markup, "")
    assert row == {"sku": "Y987654321"}
    for control in ('<button id="add-to-cart">Buy</button>', "<button>Add to cart</button>"):
        row, _ = landing_page(markup + f'<div class="product shipping-taxable">{control}</div>', "")
        assert row["availability"] == "InStock"
    row, _ = landing_page(markup + '<div id="availability">Out of stock</div>', "")
    assert row["availability"] == "OutOfStock"
