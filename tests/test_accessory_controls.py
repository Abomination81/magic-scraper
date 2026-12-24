"""A refill cart must not supply stock evidence for the main product."""

import pytest

from magic_scraper.page_extract import extract_html, selectors


PRIMARY = """
<section class="shopify-section">
  <h1>Fountain pen</h1>
  <form id="pen" action="/cart/add">
    <input type="hidden" name="id" value="101">
    <button disabled>Sold out • $80</button>
  </form>
</section>"""
BUTTON = '<button class="add-to-cart" type="button">Add to Cart</button>'


def extract(control, *, primary=PRIMARY, status="OutOfStock"):
    body = f"""
    <script type="application/ld+json">
    {{"@type":"Product","name":"Fountain pen","sku":"PEN-1",
      "offers":{{"price":"80","availability":"{status}"}}}}
    </script>
    <main>{primary}
      <div class="shopify-section">
        <h2>Refills</h2>
        <div class="product-modal-overlay">{control}</div>
      </div>
    </main>"""
    page = extract_html(body, "https://shop.test/products/pen", selectors("", {}, ""))
    return page.sections["product_details"][0], page.sections["product_evidence"][0]


@pytest.mark.parametrize("control", [BUTTON, "<button>Add to Cart</button>"])
def test_unbound_accessory_cart_cannot_contradict_main_offer(control):
    row, evidence = extract(control)
    assert (row["sku"], row["price"], row["availability"]) == ("PEN-1", "80", "OutOfStock")
    assert evidence["observations"]["availability"] == {"json_ld": "OutOfStock"}
    assert "conflicts" not in evidence


def test_accessory_cart_cannot_invent_missing_stock():
    row, evidence = extract(BUTTON, status="")
    assert "availability" not in row
    assert "availability" not in evidence["observations"]


@pytest.mark.parametrize(
    "control",
    [
        '<button form="pen">Add to Cart</button>',
        f"<form>{BUTTON}</form>",
        f'<div data-variant-id="101">{BUTTON}</div>',
        f'<div data-sku="PEN-1">{BUTTON}</div>',
        f'<input name="id" value="101">{BUTTON}',
    ],
)
def test_bound_controls_keep_independent_stock_observation(control):
    _, evidence = extract(control)
    assert evidence["observations"]["availability"]["visible"] == "InStock"
    assert evidence["conflicts"] == ["availability"]


@pytest.mark.parametrize("primary", ["", PRIMARY.replace('name="id"', 'name="quantity"'), PRIMARY * 2])
def test_requires_one_identifiable_primary_section(primary):
    _, evidence = extract(BUTTON, primary=primary)
    assert evidence["observations"]["availability"]["visible"] == "InStock"


def test_primary_modal_still_supplies_stock():
    modal = f'<div class="product-modal-overlay">{BUTTON}</div>'
    primary = PRIMARY.replace("</section>", modal + "</section>")
    _, evidence = extract("", primary=primary)
    assert evidence["observations"]["availability"]["visible"] == "InStock"
