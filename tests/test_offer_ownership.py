"""Keep the selected product separate from adjacent offers."""

import json

import pytest
from bs4 import BeautifulSoup

from magic_scraper.page_extract import Page, extract_html, selectors
from magic_scraper.page_products import product_details
from magic_scraper.page_sniper import apply_sniper_schema, parse_want_schema


def extract(sibling, *, stock=None, primary="<button disabled>Sold out</button>", first=False):
    offer = {"price": "80", "priceCurrency": "USD"}
    if stock:
        offer["availability"] = stock
    product = {"@type": "Product", "name": "Fountain Pen", "sku": "PEN-1", "offers": offer}
    panel = f"""<section><h1>Fountain Pen</h1>
        <form id="pen" action="/cart/add"><input type="hidden" name="id" value="101">
        {primary}</form></section>"""
    markup = f"""<head><script type="application/ld+json">{json.dumps(product)}</script></head>
        <body><main>{sibling + panel if first else panel + sibling}</main></body>"""
    page = extract_html(markup, "https://shop.test/products/pen", selectors("", {}, ""))
    apply_sniper_schema(
        page.sections, parse_want_schema(["sku", "price", "availability"]), kind=page.kind, method=page.method
    )
    return page.sections["records"][0], page.sections["product_evidence"][0]


OTHER_SKU = '<section data-sku="REFILL-9"><h2>Refills</h2><button>Add to cart</button></section>'
OTHER_CART = """<section><h2>Refills</h2><form action="/cart/add">
    <input name="id" value="202"><button class="add-to-cart">Add</button></form></section>"""
OTHER_VARIANT = '<div data-variant-id="202"><button>Buy now</button></div>'


@pytest.mark.parametrize("sibling", [OTHER_SKU, OTHER_CART, OTHER_VARIANT])
@pytest.mark.parametrize("stock", [None, "OutOfStock"])
def test_sibling_does_not_supply_identity_or_stock(sibling, stock):
    row, evidence = extract(sibling, stock=stock)
    assert (row, evidence) == extract("", stock=stock)
    assert (row["sku"], row["price"], row.get("availability")) == ("PEN-1", "80", stock)
    assert "conflicts" not in evidence


def test_accessory_sale_cannot_replace_main_price_or_supply_stock():
    row, evidence = extract(
        """<section data-sku="REFILL-9"><h2>Refills</h2><span class="sku">REFILL-9</span>
        <del class="old-price">$80</del><ins class="sale-price">$9</ins>
        <p class="stock-status">In stock</p><button price="9" name="add">Buy now</button></section>""",
        first=True,
    )
    assert row == {"sku": "PEN-1", "price": "80"}
    assert evidence["observations"]["price"] == {"json_ld": "80"}


@pytest.mark.parametrize(
    "sibling",
    [
        OTHER_SKU.replace("REFILL-9", "PEN-1"),
        OTHER_CART.replace("202", "101"),
        '<section><button form="pen">Buy now</button></section>',
    ],
)
def test_same_item_control_still_reports_real_disagreement(sibling):
    _, evidence = extract(sibling, stock="OutOfStock")
    assert evidence["observations"]["availability"] == {"json_ld": "OutOfStock", "visible": "InStock"}
    assert evidence["conflicts"] == ["availability"]


def test_primary_cart_remains_usable_with_unrelated_sibling():
    row, _ = extract(OTHER_SKU, primary="<button>Add to cart</button>")
    assert row == {"sku": "PEN-1", "price": "80", "availability": "InStock"}


def test_keep_matching_secondary_cart_when_removing_other_offers():
    matching = OTHER_CART.replace("202", "101")
    assert extract(OTHER_SKU + matching + OTHER_CART) == extract(matching)


@pytest.mark.parametrize("other", [OTHER_SKU, OTHER_CART, OTHER_VARIANT])
@pytest.mark.parametrize("first", [True, False])
def test_nested_offer_does_not_supply_identity_or_stock(other, first):
    wrapped = f"<section><div>{other}</div></section>"
    assert extract(wrapped, first=first) == extract("")


@pytest.mark.parametrize("other", [OTHER_SKU, OTHER_CART, OTHER_VARIANT])
def test_nested_offer_does_not_hide_matching_controls_in_same_wrapper(other):
    matching = OTHER_SKU.replace("REFILL-9", "PEN-1")
    wrapped = f"<div>{other}{matching}</div>"
    assert extract(wrapped) == extract(matching)


def test_nested_cart_owns_price_and_stock_outside_form():
    other = """<article><h2>Refill</h2><del class="old-price">$80</del>
        <ins class="sale-price">$9</ins><p class="stock-status">In stock</p>
        <div><form action="/cart/add"><input name="id" value="202">
        <button>Buy now</button></form></div></article>"""
    assert extract(other) == extract("")


@pytest.mark.parametrize(
    "marker",
    [
        '<div data-variant-id="202"></div>',
        '<div data-sku="REFILL-9"></div>',
        '<form action="/cart/add"><input name="id" value="202"></form>',
    ],
)
def test_multiple_foreign_markers_still_own_their_price(marker):
    accessory = f"""<article><h2>Refill</h2>{marker}
        <del class="old-price">$80</del><ins class="sale-price">$9</ins>
        <form action="/cart/add"><input name="id" value="202"></form></article>"""
    assert extract(accessory) == extract("")


def test_card_with_distinct_cart_owners_preserves_main_button():
    main = '<form action="/cart/add"><input name="id" value="101"><button>Buy now</button></form>'
    refill = '<form action="/cart/add"><input name="id" value="202"></form>'
    assert extract(f"<article>{main}{refill}</article>") == extract(main)


def test_foreign_cart_does_not_hide_externally_bound_primary_button():
    button = '<button form="pen">Buy now</button>'
    sibling = OTHER_CART.replace("</section>", button + "</section>")
    assert extract(sibling) == extract(button)


@pytest.mark.parametrize("stock", [None, "OutOfStock"])
def test_detached_button_uses_its_form_owner(stock):
    sibling = """<article><form id="refill" action="/cart/add">
        <input name="id" value="202"></form></article>
        <aside><button form="refill">Add to cart</button></aside>"""
    assert extract(sibling, stock=stock) == extract("", stock=stock)


@pytest.mark.parametrize("hidden", [True, False])
def test_separate_pen_control_cannot_transfer_a_refill_discount(hidden):
    button = '<button form="pen">Buy now</button>'
    sibling = f"""<article><h2>Refill</h2><del class="old-price">$80</del>
        <ins class="sale-price">$9</ins><form id="refill" action="/cart/add">
        <input name="id" value="202"></form><div {"hidden" if hidden else ""}>{button}</div>
        <button form="refill">Buy now</button></article>"""
    assert extract(sibling) == extract("" if hidden else button)


def test_extracting_product_details_preserves_the_shared_dom():
    product = {"@type": "Product", "sku": "PEN-1", "name": "Pen", "offers": {"price": "80"}}
    body = f"""<body><main>
        <section><h1>Pen</h1><form action="/cart/add"><input name="id" value="101"></form></section>
        {OTHER_SKU}</main></body>"""
    soup = BeautifulSoup(body, "lxml")
    before = str(soup)
    page = Page("html", sections={"json_ld": [product]})
    product_details(soup, "https://shop.test/products/pen", page)
    assert str(soup) == before
    assert page.sections["product_details"][0]["sku"] == "PEN-1"


def test_explicit_selectors_still_see_the_original_sibling():
    body = f"<main><section><h1>Pen</h1></section>{OTHER_SKU}</main>"
    selected = selectors("section[data-sku]", {"category": "h2"}, "")
    page = extract_html(body, "https://shop.test/products/pen", selected)
    assert page.sections["records"] == [{"category": "Refills"}]
