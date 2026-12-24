"""A special-order status must describe the selected item."""

import pytest

from magic_scraper.page_extract import extract_page, selectors
from magic_scraper.page_sniper import apply_sniper_schema, parse_want_schema


TABLE = """<table>
    <tr><td><span class="label">Supplier item #:</span> <span class="value">R-42</span></td></tr>
    <tr><td><span class="label">Status:</span>
        <span class="value">Special Order Only <a href="/help"></a></span></td></tr>
</table>"""


def extract(table):
    body = (
        """<script type="application/ld+json">
        {"@type":"Product","sku":"R-42","name":"Relay",
         "offers":{"price":"18.50","priceCurrency":"USD","availability":"OutOfStock"}}
        </script><main><h1>Relay</h1>"""
        + table
        + """
        <p class="discontinued">This product has been discontinued.</p></main>"""
    )
    return extract_page(
        body, "https://store.test/relay", {"content-type": "text/html"}, selectors("", {}, "")
    )


def test_special_order_keeps_discontinued_price_excluded():
    page = extract(TABLE)
    report = apply_sniper_schema(
        page.sections, parse_want_schema(["price", "sku", "availability"]), method=page.method, kind=page.kind
    )
    assert page.sections["records"] == [{"sku": "R-42", "availability": "OutOfStock"}]
    assert page.sections["product_details"][0]["order_option"] == "special_order"
    facts = page.sections["product_evidence"][0]
    assert facts["price_excluded"] == "discontinued"
    assert facts["observations"]["price"] == {"json_ld": "18.50"}
    assert facts["observations"]["availability"] == {"json_ld": "OutOfStock"}
    assert facts["observations"]["order_option"] == {"visible": "special_order"}
    assert report["offer_context"]["order_option"] == "special_order"


@pytest.mark.parametrize(
    "table",
    [
        TABLE.replace("R-42", "R-420"),
        TABLE.replace("Status:", "Service:"),
        TABLE.replace("Special Order Only", "Special Order Only for accessories"),
        TABLE.replace("<tr>", "<tr hidden>"),
        TABLE.replace("</table>", "<tr><td>SKU: R-43</td></tr></table>"),
        TABLE.replace("</table>", "<tr><td>Status: In stock</td></tr></table>"),
        f'<section class="related">{TABLE}</section>',
        "<p>Special Order Only</p>",
    ],
)
def test_unrelated_or_ambiguous_status_is_ignored(table):
    assert "order_option" not in extract(table).sections["product_details"][0]
