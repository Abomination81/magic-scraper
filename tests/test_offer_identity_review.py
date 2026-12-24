"""Keep displayed product codes, internal IDs and requested items distinct."""

import json

import pytest

from magic_scraper.page_extract import extract_html, selectors
from magic_scraper.page_sniper import apply_sniper_schema, parse_want_schema


def extract(markup, url, wanted=("sku", "price")):
    page = extract_html(markup, url, selectors("", {}, ""))
    report = apply_sniper_schema(
        page.sections, parse_want_schema(list(wanted)), method=page.method, kind=page.kind
    )
    return page.sections["product_details"][0], page.sections["product_evidence"][0], report


LABELS = "<p>Kód: LIGHT CO ZX-20/A</p><p>Produktové číslo: ZX-20/A</p>"


def catalog(labels=LABELS, action="/enquire", **overrides):
    item = {
        "@type": "Product",
        "name": "Lamp (ZX-20/A)",
        "mpn": "LIGHT CO ZX-20/A",
        "offers": {"price": "39", "availability": "OutOfStock"},
        **overrides,
    }
    return extract(
        f"""<script type="application/ld+json">{json.dumps(item)}</script>
        <main><article><h1>Lamp (ZX-20/A)</h1><div>{labels}</div>
        <form action="{action}"><input type="hidden" name="ProductId" value="00045678"></form>
        <img src="/images/00045678/front.jpg"></article></main>""",
        "https://shop.test/lamp-00045678",
    )


def test_displayed_code_keeps_spaces_and_internal_id_has_its_own_evidence():
    row, facts, report = catalog(LABELS + "<aside><p>Kód: different</p></aside>")
    assert row["sku"] == row["mpn"] == "LIGHT CO ZX-20/A"
    assert row["product_number"] == "ZX-20/A"
    assert row["product_id"] == "00045678"
    assert (row["price"], row["availability"]) == ("39", "OutOfStock")
    assert facts["observations"]["product_id"] == dict.fromkeys(
        ("product_form", "product_image", "page_url"), row["product_id"]
    )
    assert facts["observations"]["sku"] == {"visible": row["sku"], "json_ld_mpn": row["mpn"]}
    assert report["field_basis"]["sku"] == "displayed_product_code"
    assert "conflicting_fields" not in report


@pytest.mark.parametrize(
    "labels",
    [
        LABELS + "<p>Kód: OTHER ZX-20/A</p>",
        LABELS.replace("LIGHT CO", "OTHER"),
        LABELS.replace("číslo: ZX-20/A", "číslo: ZX-20"),
        LABELS.replace("</p><p>", "</p><p hidden>"),
        LABELS.replace("</p><p>", "</p></div><div><p>"),
    ],
)
def test_inconsistent_or_incomplete_labels_cannot_turn_a_form_id_into_a_sku(labels):
    row, facts, report = catalog(labels)
    assert facts["observations"]["product_id"]["product_form"] == "00045678"
    assert "sku" not in row and "sku" in report["missing_fields"]


def test_product_number_must_identify_the_same_heading():
    row, _, report = catalog(name="Lamp (ZX-20/AB)")
    assert "sku" not in row and "sku" in report["missing_fields"]


def test_earlier_cart_id_fallback_cannot_silently_disagree_with_displayed_code():
    row, facts, report = catalog(action="/cart")
    assert row["sku"] == "00045678"
    assert facts["observations"]["sku"]["displayed_product_code"] == "LIGHT CO ZX-20/A"
    assert report["conflicting_fields"] == ["sku"]


def test_preserve_explicit_sku_and_ignore_unrelated_labels():
    assert catalog(sku="STORE-77")[0]["sku"] == "STORE-77"
    assert catalog(f'<div class="related">{LABELS}</div>')[0]["sku"] == "00045678"


def selection(requested, extra="", wanted=("sku", "price")):
    return extract(
        f"""<html><head><link rel="canonical" href="/dp/M123456789"></head><body>
        <div id="title_feature_div" data-csa-c-asin="M123456789">
          <h1><span id="productTitle">Lamp, blue</span></h1>
        </div>
        <div id="buybox"><form id="addToCart">
          <input type="hidden" name="ASIN" value="M123456789">{extra}
        </form></div></body></html>""",
        f"https://www.amazon.test/gp/product/{requested}/ref=test",
        wanted,
    )


def test_confirmed_selection_retains_requested_asin_and_reports_conflict():
    row, facts, report = selection("P987654321")
    assert row == {"sku": "M123456789"}
    assert facts["requested_asin"] == "P987654321"
    assert facts["selected_asin"] == row["sku"]
    assert report["conflicting_fields"] == ["sku"]
    assert report["source_counts"]["sku"] == 3
    assert report["field_confidence"]["sku"] < 0.5


def test_price_and_stock_only_projection_retains_identity_conflict():
    row, _, report = selection(
        "P987654321",
        '<div class="product-price">23.50</div><div id="availability">Out of stock</div>',
        wanted=("price", "availability"),
    )
    assert row["price"] == "23.50" and row["availability"] == "OutOfStock"
    assert set(report["conflicting_fields"]) == {"price", "availability"}


def test_matching_asin_is_not_a_conflict():
    row, facts, report = selection("M123456789")
    assert row == {"sku": "M123456789"}
    assert "conflicting_fields" not in report and "selected_asin" not in facts


def test_disagreeing_cart_base_cannot_confirm_the_selected_item():
    row, facts, report = selection(
        "P987654321", '<input type="hidden" name="items[0.base][asin]" value="P987654321">'
    )
    assert row == {"sku": "P987654321"}
    assert "selected_asin" not in facts and "cart_form" not in facts["observations"]["sku"]
    assert report["conflicting_fields"] == ["sku"]
