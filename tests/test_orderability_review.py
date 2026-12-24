"""Ordering and delivery are separate from inventory for the selected product."""

import pytest

from magic_scraper.page_extract import extract_page, selectors
from magic_scraper.page_sniper import apply_sniper_schema, parse_want_schema


def offer(markup):
    page = extract_page(
        f'<main data-sku="M-72" data-price="12">{markup}</main>',
        "https://store.test/item",
        {"content-type": "text/html"},
        selectors("", {}, ""),
    )
    apply_sniper_schema(
        page.sections, parse_want_schema(["sku", "price", "availability"]), method=page.method, kind=page.kind
    )
    sections = page.sections
    return sections["product_details"][0], sections["product_evidence"][0], sections["records"][0]


CART = '<button class="add-to-cart">Add to cart</button>'
NO_STOCK = '<link itemprop="availability" href="https://schema.org/OutOfStock">'
SPECIAL = '<div id="product-availability"><strong>Sur commande</strong><br>Délai variable.</div>'


def test_special_order_does_not_contradict_explicit_inventory():
    details, facts, row = offer(NO_STOCK + "<form>" + SPECIAL + CART + "</form>")
    assert row == {"sku": "M-72", "price": "12", "availability": "OutOfStock"}
    assert details["order_option"] == "special_order"
    assert facts["observations"]["order_option"] == {"visible": "special_order"}
    assert facts["observations"]["availability"] == {"microdata": "OutOfStock"}
    assert not facts.get("conflicts")


def test_orderable_is_distinct_from_stock_and_does_not_override_other_sources():
    lead_time = "<li><b>Rok dobave:</b> 3–6 delovnih dni</li>"
    label = f'<ul class="product-info"><li><b>Razpoložljivost:</b> Dobavljivo</li>{lead_time}</ul>'
    details, facts, row = offer(label)
    assert row == {"sku": "M-72", "price": "12"}
    assert details["order_option"] == "orderable"
    assert "availability" not in facts["observations"]
    assert "availability" not in facts.get("basis", {})
    assert offer(label.replace(lead_time, ""))[2]["availability"] == "InStock"
    assert offer(label.replace("Dobavljivo", "Na zalogi"))[2]["availability"] == "InStock"
    assert offer(label.replace("Dobavljivo", "Ni na zalogi"))[2]["availability"] == "OutOfStock"
    assert offer(NO_STOCK + label)[2]["availability"] == "OutOfStock"


def test_only_qualified_purchase_controls_lose_inferred_stock():
    _, facts, row = offer(CART)
    assert row["availability"] == "InStock"
    assert facts["basis"]["availability"] == "purchase_control"
    _, facts, row = offer(SPECIAL + CART)
    assert "availability" not in row
    assert "availability" not in facts
    assert "availability" not in facts["observations"]
    _, facts, row = offer(NO_STOCK + '<div id="availability">In stock</div>' + SPECIAL + CART)
    assert facts["conflicts"] == ["availability"]


def test_configurable_order_does_not_confirm_inventory():
    details, facts, row = offer(
        '<form id="add-to-cart"><input type="radio" name="attributes[format]" checked>' + CART + "</form>"
    )
    assert details["order_option"] == "configurable"
    assert facts["observations"]["order_option"] == {"visible": "configurable"}
    assert "availability" not in row


DELIVERY = (
    '<div id="availability">Dieser Artikel kann nicht an den gewählten Lieferort geliefert werden.</div>'
)


def test_delivery_limit_is_local_to_the_destination():
    details, facts, row = offer(DELIVERY + CART)
    assert details["delivery_restriction"] == "selected_destination"
    assert facts["delivery_restriction"] == "visible"
    assert row == {"sku": "M-72", "price": "12"}
    assert "availability" not in facts["observations"]
    assert offer(DELIVERY + NO_STOCK)[2]["availability"] == "OutOfStock"


@pytest.mark.parametrize("attrs", ['class="related"', 'class="d-none"', 'data-sku="OTHER"'])
def test_other_or_hidden_status_is_not_an_order_or_delivery_signal(attrs):
    details, _, _ = offer(f'<div {attrs}>{DELIVERY}<div class="stock-status">Sur commande</div></div>')
    assert "delivery_restriction" not in details
    assert "order_option" not in details
