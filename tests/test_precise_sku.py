"""Opaque SKU values and catalog record IDs have separate evidence."""

import json

import pytest

from magic_scraper.page_extract import extract_html, selectors
from magic_scraper.page_sniper import apply_sniper_schema, parse_want_schema

URL = "https://shop.test/supply/"


def product(sku, label, *, replace=None):
    item = {
        "@type": "Product",
        "url": URL,
        "name": "Cable",
        "sku": sku,
        "offers": {"price": "5.25", "availability": "InStock"},
    }
    markup = f"""
    <link rel="alternate" type="application/json" href="https://shop.test/wp-json/wp/v2/product/907">
    <meta property="product:retailer_item_id" content="907">
    <script type="application/ld+json">{json.dumps(item)}</script>
    <main>
      <div id="product-907" class="product product-type-simple shipping-taxable">
        <div class="summary">
          <h1>Cable</h1>
          <div class="product_meta">
            <span class="sku_wrapper">SKU: <span class="sku">{label}</span></span>
          </div>
        </div>
      </div>
    </main>"""
    if replace:
        assert replace[0] in markup
        markup = markup.replace(*replace)
    page = extract_html(markup, URL, selectors("", {}, ""))
    report = apply_sniper_schema(
        page.sections, parse_want_schema(["price", "sku", "availability"]), method=page.method, kind=page.kind
    )
    return page.sections, report


def test_exact_sku_survives_typed_projection():
    sku = "XY7  PL"
    sections, report = product(sku, sku)
    evidence = sections["product_evidence"][0]
    assert sections["product_details"][0]["sku"] == sku
    assert evidence["observations"]["sku"] == {"visible": sku, "json_ld": sku}
    assert evidence["observations"]["product_id"] == {
        "open_graph": "907",
        "alternate_json": "907",
        "product_container": "907",
    }
    assert sections["records"][0]["sku"] == sku
    assert not report.get("conflicting_fields")


def test_corroborated_catalog_id_is_separate_from_exact_sku():
    sections, report = product("XY7 PL", "XY7 PL")
    assert sections["records"][0]["sku"] == "XY7 PL"
    assert not report.get("conflicting_fields")
    assert report["source_counts"]["sku"] == 2


@pytest.mark.parametrize("label", ["XY7  PL", "xy7 PL", "XY7-PL", "XY7 PL2"])
def test_different_labeled_code_cannot_confirm_structured_sku(label):
    sections, report = product("XY7 PL", label)
    assert report["conflicting_fields"] == ["sku"]
    observations = sections["product_evidence"][0]["observations"]
    assert observations["sku"]["open_graph"] == "907"
    assert "visible_text" not in observations["sku"]
    assert "product_id" not in observations


@pytest.mark.parametrize(
    "replace",
    [
        ("product:retailer_item_id", "product:sku"),
        ('"offers": {', '"offers": {"sku": "XY7  PL", '),
        ('"offers": {', '"offers": {"url": "https://shop.test/other/", '),
        ("XY7 PL</span>", "<span hidden>XY7 PL</span></span>"),
        ("<main>", '<main data-sku="XY7  PL">'),
        ("product-907", "product-912"),
        ("product/907", "product/912"),
        ("https://shop.test/wp-json", "https://other.test/wp-json"),
        ('class="sku"', 'class="sku" hidden'),
        ("product-type-simple", "product-type-variable"),
        ("<h1>Cable", "<h1>Spare"),
        ("<main>", '<main><meta property="product:sku" content="DIFFERENT">'),
        ("<main>", '<main class="related">'),
        ("</span></span>", '</span><span class="sku">R99</span></span>'),
    ],
)
def test_ambiguity_does_not_discard_retailer_identifier(replace):
    sections, report = product("XY7 PL", "XY7 PL", replace=replace)
    assert report["conflicting_fields"] == ["sku"]
    assert "product_id" not in sections["product_evidence"][0]["observations"]


@pytest.mark.parametrize("other", ["A1  B", "A1\tB", "A1\u00a0B", "a1 B"])
def test_direct_sku_sources_preserve_distinct_identifiers(other):
    markup = f"""
      <script type="application/ld+json">{{"@type":"Product", "sku":"A1 B"}}</script>
      <main><span itemprop="sku">{other}</span></main>"""
    page = extract_html(markup, URL, selectors("", {}, ""))
    evidence = page.sections["product_evidence"][0]
    assert evidence["conflicts"] == ["sku"]
    assert evidence["observations"]["sku"] == {"json_ld": "A1 B", "microdata": other}
