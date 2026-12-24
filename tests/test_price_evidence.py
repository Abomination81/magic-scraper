"""Check price observations independently from the selected offer."""

import json

import pytest

from magic_scraper.page_extract import extract_html, selectors


def extract(body, *, price="11.99", currency="GBP", meta=""):
    item = {
        "@type": "Product",
        "sku": "ITEM-42",
        "offers": {"price": price, "priceCurrency": currency, "availability": "InStock"},
    }
    page = extract_html(
        f'{meta}<script type="application/ld+json">{json.dumps(item)}</script><main>{body}</main>',
        "https://shop.test/product",
        selectors("", {}, ""),
    )
    return page.sections["product_details"][0], page.sections["product_evidence"][0]


@pytest.mark.parametrize(
    "label,expected",
    [
        ('<span class="price__current">£11<sup>99\n</sup></span>', "11.99"),
        ("£11.<sup>99</sup>", "11.99"),
        ("£11.99<sup>1</sup>", "11.99"),
        ("£11.99<sup hidden>22</sup>", "11.99"),
        ("£11<sup>05</sup>", "11.05"),
        ("£1 199", "1199"),
    ],
)
def test_visible_price_preserves_fraction_and_real_disagreements(label, expected):
    row, evidence = extract(f'<div class="product-price">{label}<div hidden>Unavailable</div></div>')
    assert (row["sku"], row["price"], row["availability"]) == ("ITEM-42", "11.99", "InStock")
    assert evidence["price"] == "json_ld"
    assert evidence["observations"]["price"]["visible"] == expected
    assert evidence.get("conflicts", []) == ([] if expected == "11.99" else ["price"])


@pytest.mark.parametrize("placeholder", ["undefined", "null", "N/A"])
def test_invalid_open_graph_currency_cannot_conflict_with_usd(placeholder):
    meta = f'<meta property="og:price:currency" content="{placeholder}">'
    row, evidence = extract("$2.99", price="2.99", currency="USD", meta=meta)
    assert (row["price"], row["price_currency"]) == ("2.99", "USD")
    assert evidence["price_currency"] == "json_ld"
    assert evidence["observations"]["price_currency"] == {"json_ld": "USD"}
    assert "conflicts" not in evidence


def test_invalid_product_currency_does_not_mask_a_real_open_graph_conflict():
    meta = """
    <meta property="product:price:currency" content="undefined">
    <meta property="og:price:currency" content="EUR">
    """
    row, evidence = extract("£11.99", meta=meta)
    assert row["price_currency"] == "GBP"
    assert evidence["observations"]["price_currency"] == {"json_ld": "GBP", "open_graph": "EUR"}
    assert evidence["conflicts"] == ["price_currency"]


@pytest.mark.parametrize(
    "label",
    [
        "£11<sup><b>99</b></sup><span hidden>£19.95</span>",
        '<span class="d-none">£99</span>£11.99',
        '£11.99<product-price selected="11"><span>£15</span></product-price>',
    ],
)
def test_visible_price_uses_only_digits_owned_by_the_label(label):
    _, facts = extract(f'<div class="product-price">{label}</div>')
    assert facts["observations"]["price"]["visible"] == "11.99"
    assert "conflicts" not in facts
