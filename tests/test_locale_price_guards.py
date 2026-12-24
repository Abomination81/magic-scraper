"""An offer amount must stand on its own and keep its original precision."""

from decimal import Decimal

import pytest
from bs4 import BeautifulSoup

from magic_scraper.page_extract import extract_html, selectors
from magic_scraper.page_sniper import apply_sniper_schema, parse_want_schema
from magic_scraper.product_offers import _amount, _offer_price, matching_offer


@pytest.mark.parametrize(
    "label,expected",
    [
        ("Rp 1.250.000", "1250000"),
        ("Rp12.345.678", "12345678"),
        ("IDR 12.345.678.900", "12345678900"),
        ("99 € 95", "99.95"),
        ("12€50", "12.50"),
        ("0\u202f€\u00a005", "0.05"),
        ("US$1,299.99", "1299.99"),
        ("1.299,99 €", "1299.99"),
        ("1\u202f299,99 €", "1299.99"),
        ("CHF 1’299.90", "1299.90"),
        ("CHF 1'299.90", "1299.90"),
        ("1 299,00 zł", "1299.00"),
        ("₹1,23,456.78", "123456.78"),
        ("JPY 3,800", "3800"),
        ("€ 0,00", "0.00"),
        ("49,- €", "49"),
        ("USD 7.5", "7.5"),
        ("AED 99.00", "99.00"),
        ("1.234,5 R$", "1234.5"),
        ("₲ 8.000,00", "8000.00"),
        ("1 299,95 Kč", "1299.95"),
        ("KWD 107.990", "107.990"),
        ("$29.99 CAD", "29.99"),
        ("Price £ 25", "25"),
        ("Rp 1.250", "1.250"),
        ("107.990", "107.990"),
        ("19.9500", "19.9500"),
        ("123456789012345678.000001", "123456789012345678.000001"),
    ],
)
def test_single_amount_keeps_decimal_places(label, expected):
    assert _amount(label) == expected
    assert _amount(expected) == expected


@pytest.mark.parametrize(
    "label",
    [
        "Save 30%",
        "Free shipping",
        "2 for $15",
        "$10 – $20",
        "Was $99 now $79",
        "Now $88 – $99 each",
        "Now 2 for $88",
        "Save $88 each",
        "Now $88 off",
        "SKU 88 each",
        "Now €88 USD each",
        "From £12 to £20",
        "SKU 123456",
        "-5.00 USD",
        "Out of stock",
        "€",
        "Call for pricing",
        "4 x 19.95 €",
        "Save $30",
        "$30 off",
        "30%",
        "Shipping $9.99",
        "Product ID: 123456",
        "EAN123456",
        "123456 UPC",
        "SKU 123.456",
        "ABC-123456",
        "Pack of 12",
        "$-5.00",
        "€12 €50",
        "12€5",
        "12€500",
        "12.99€50",
        "12€50/month",
        "2 × 12€50",
        "2 12€50",
        "2 19.95 €",
        "12 50",
        "€12 USD",
        "1,23,45",
        "12.50 19.95",
        "99 € 95 €",
        "SKU 99 € 95",
        "1.250.000",
        "Rp 1.25.000",
        "Rp 1.250.00",
        "Rp 1.250.000 - 2.000.000",
        "Save Rp 1.250.000",
        "Rp 1.250.000 x 2",
        "Rp 1.250.000 USD",
        "12€50" + " " * 500 + "per pack",
        "1234567890123456789€00",
        "Rp 1.000.000.000.000.000.000",
    ],
)
def test_unrelated_or_ambiguous_text_is_not_an_amount(label):
    assert _amount(label) == ""


@pytest.mark.parametrize("label,expected", [("Now $88", "88"), ("$88.00 each", "88.00")])
def test_labeled_visible_price_conflicts_with_json_ld(label, expected):
    page = extract_html(
        '<script type="application/ld+json">{"@type":"Product","sku":"A001","offers":{"price":"12"}}</script>'
        f'<main><span class="product-price">{label}</span></main>',
        "https://shop.test/product",
        selectors("", {}, ""),
    )
    report = apply_sniper_schema(
        page.sections, parse_want_schema(["sku", "price"]), method=page.method, kind=page.kind
    )
    observations = page.sections["product_evidence"][0]["observations"]
    assert observations["price"] == {"json_ld": "12", "visible": expected}
    assert report["conflicting_fields"] == ["price"]


@pytest.mark.parametrize(
    "label,currency,price",
    [
        ("Rp 1.250.000", "IDR", "1250000"),
        ("99 € 95", "EUR", "99.95"),
        ("12€50", "EUR", "12.50"),
        ("NOW: 12€50 each", "EUR", "12.50"),
    ],
)
def test_localized_display_requires_matching_currency_amount_and_offer(label, currency, price):
    scope = BeautifulSoup(f'<main><span class="price-is">{label}</span></main>', "html.parser")
    offers = [{"priceCurrency": currency, "price": value} for value in (price, "20")]
    assert matching_offer(scope, offers, currency) == {
        "price": price,
        "price_currency": currency,
        "price_basis": "displayed_offer",
    }
    assert not _offer_price(label, "USD", {Decimal(price)})
    assert not _offer_price(label, currency, {Decimal("20")})
    scope.span["hidden"] = ""
    assert not matching_offer(scope, offers, currency)


def test_single_dot_needs_unambiguous_offer_evidence_to_mean_thousands():
    assert _amount("$17.000") == "17.000"
    assert _offer_price("$17.000", "CLP", {Decimal("17000")}) == "17000"
    assert not _offer_price("$17.000", "CLP", {Decimal("17"), Decimal("17000")})


def test_selected_price_excludes_discount_and_id_nodes():
    page = extract_html(
        '<main data-sku="123456"><span class="product-price">12€50</span>'
        '<span class="product-price">Save 30%</span><span class="product-price">SKU 123456</span></main>',
        "https://shop.test/product",
        selectors("", {}, ""),
    )
    assert page.sections["product_details"] == [{"sku": "123456", "price": "12.50", "price_currency": "EUR"}]
    assert page.sections["product_evidence"][0]["observations"]["price"] == {"visible": "12.50"}


def test_displayed_minimum_keeps_visible_confirmation_and_conflicting_event():
    page = extract_html(
        """<html><head><meta property="product:price:amount" content="24.99">
        <script type="application/ld+json">{"@type":"Product","sku":"B42","offers":[
          {"price":"24.99","priceCurrency":"EUR"},{"price":"39.99","priceCurrency":"EUR"}
        ]}</script>
        <script>dataLayer.push({"event":"view_item","ecommerce":{"currency":"EUR",
          "items":[{"sku":"B42","price":21}]}});</script>
        </head><body><main><p>from\n24,99&nbsp;€</p></main></body></html>""",
        "https://shop.test/product",
        selectors("", {}, ""),
    )
    evidence = page.sections["product_evidence"][0]
    assert evidence["basis"]["price"] == "displayed_from"
    assert evidence["observations"]["price"] == {
        "json_ld": "24.99",
        "open_graph": "24.99",
        "visible_text": "24.99",
        "product_event": "21",
    }
    assert evidence["conflicts"] == ["price"]
