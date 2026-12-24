"""Ground truth examples for independent product evidence, variants and fallback."""

import json

from magic_scraper.page_extract import extract_page, selectors
from magic_scraper.page_sniper import apply_sniper_schema, parse_want_schema


def product(body, *, wanted=("sku", "price", "availability")):
    page = extract_page(
        body, "https://shop.test/products/fixture", {"content-type": "text/html"}, selectors("", {}, "")
    )
    report = apply_sniper_schema(
        page.sections, parse_want_schema(list(wanted)), method=page.method, kind=page.kind
    )
    return page.sections.get("records", []), report


def linked(data):
    return '<script type="application/ld+json">' + json.dumps(data) + "</script>"


def test_json_ld_accepts_one_terminator_but_never_an_expression():
    data = {"@type": "Product", "sku": "LM-42", "offers": {"price": "4.38", "availability": "OutOfStock"}}
    script = linked(data).replace("</script>", ";  \n</script>")
    result, report = product(script)
    assert result == [{"sku": "LM-42", "price": "4.38", "availability": "OutOfStock"}]
    assert report["field_sources"]["price"] == "json_ld"
    for tail in (";", "window.other=true", '{"sku":"extra"}'):
        assert not product(script.replace("</script>", tail + "</script>"))[0]


def test_microdata_with_related_products():
    result, report = product("""<div itemscope itemtype="https://schema.org/Product"><h1>Rain jacket</h1>
        <meta itemprop="sku" content="000134">
        <div itemprop="offers" itemscope itemtype="https://schema.org/Offer">
        <meta itemprop="price" content="199.99"><link itemprop="availability" href="https://schema.org/InStock">
        <div itemprop="shippingDetails"><span itemprop="price">4.00</span></div></div>
        <div itemscope itemtype="https://schema.org/Product"><span itemprop="sku">Related</span>
        <span itemprop="price">5.00</span></div></div>""")
    assert result == [{"sku": "000134", "price": "199.99", "availability": "InStock"}]
    assert report["field_sources"]["price"] == "microdata"


def test_no_single_price_when_variants_differ():
    offers = [
        {"price": "20", "priceCurrency": "USD", "availability": "InStock"},
        {"price": "30", "priceCurrency": "USD", "availability": "OutOfStock"},
    ]
    for variants in (offers, offers[::-1]):
        result, report = product(linked({"@type": "Product", "sku": "x", "offers": variants}))
        assert result == [{"sku": "x", "availability": "InStock"}]
        assert report["missing_fields"] == ["price"]


def test_nested_main_entity_and_conflicting_price():
    page = linked(
        {
            "@type": "WebPage",
            "mainEntity": {
                "@type": "Product",
                "sku": "A",
                "offers": {"price": "100.00", "availability": "OutOfStock"},
            },
        }
    )
    result, report = product(page + '<meta property="product:price:amount" content="120">')
    assert report["conflicting_fields"] == ["price"]
    assert report["field_confidence"]["price"] < 0.5
    assert result[0]["availability"] == "OutOfStock"


def test_localized_sale_price_and_literal_stock():
    result, report = product("""<meta property="product:retailer_item_id" content="003">
       <meta property="product:price:amount" content="1699">
       <meta property="product:sale_price:amount" content="1.249,99">
       <meta property="product:availability" content="out of stock">
       <button class="add-to-cart" disabled>Unavailable</button>""")
    assert report["field_sources"]["price"] == "open_graph"
    assert result == [{"sku": "003", "price": "1249.99", "availability": "OutOfStock"}]


def test_missing_price_cannot_be_filled_by_shipping_only():
    result, report = product(
        linked({"@type": "Product", "sku": "A", "offers": {"shippingDetails": {"price": "8.00"}}})
    )
    assert "price" in report["missing_fields"] and result == [{"sku": "A"}]


def test_variant_choice_matches_page_url_not_other_product():
    items = [
        {"@type": "Product", "url": "/products/other", "sku": "2", "offers": {"price": "99"}},
        {
            "@type": "Product",
            "url": "/products/fixture",
            "sku": "1",
            "offers": {"price": "59", "availability": "InStock"},
        },
    ]
    result, report = product(linked(items))
    assert result == [{"sku": "1", "price": "59", "availability": "InStock"}]


def test_hidden_or_disabled_purchase_control_is_not_stock_evidence():
    for attrs in ("hidden", "disabled", 'aria-hidden="true"', 'style="display:none"', 'aria-disabled="true"'):
        html = f'<div data-sku="A15"><span class="product-price">€4,25</span><button {attrs} class="add-to-cart">Buy</button></div>'
        rows, report = product(html)
        assert rows == [{"sku": "A15", "price": "4.25"}]
        assert report["missing_fields"] == ["availability"]


def test_explicit_unavailable_text_takes_priority_over_purchase_control():
    html = '<main data-sku="A15"><div class="product-price">$8</div><p id="availability">Not in stock</p><button class="add-to-cart">Buy</button></main>'
    rows, _ = product(html)
    assert rows[0]["availability"] == "OutOfStock"


def test_local_references_and_one_real_unit_price():
    data = {
        "@graph": [
            {"@type": "WebPage", "mainEntity": {"@id": "#prod"}},
            {"@type": "Product", "@id": "#prod", "sku": "BOOK1", "offers": {"@id": "#offer"}},
            {
                "@id": "#offer",
                "@type": "Offer",
                "availability": "InStock",
                "priceSpecification": [
                    {"@type": "UnitPriceSpecification", "priceType": "ListPrice", "price": 40},
                    {"@type": "UnitPriceSpecification", "price": 29},
                    {"@type": "DeliveryChargeSpecification", "price": 4},
                ],
            },
        ]
    }
    rows, report = product(linked(data))
    assert rows == [{"price": "29", "sku": "BOOK1", "availability": "InStock"}]
    assert report["field_sources"]["price"] == "json_ld"


def test_purchase_translation_and_merchant_data_defaults():
    html = (
        '<main data-sku="X15" data-price="75" data-sale-price="49"><button>Ajouter au panier</button></main>'
    )
    rows, _ = product(html)
    assert rows == [{"price": "49", "sku": "X15", "availability": "InStock"}]
    page = extract_page(html, "https://shop.test/", {"content-type": "text/html"}, selectors("", {}, ""))
    assert page.method == "product_details" and page.sections["records"] == rows


def test_variants_with_different_currencies_do_not_have_a_common_price():
    variants = [
        {
            "@type": "Product",
            "name": "Coat",
            "offers": {"price": 49, "priceCurrency": currency, "availability": "InStock"},
        }
        for currency in ("USD", "EUR")
    ]
    body = linked(variants)
    page = extract_page(body, "https://shop.test/", {"content-type": "text/html"}, selectors("", {}, ""))
    assert "product_details" not in page.sections
    rows, _ = product(body, wanted=("price", "price_currency", "availability"))
    assert [(r["price"], r["price_currency"]) for r in rows] == [(49, "USD"), (49, "EUR")]


def test_labeled_reference_precedes_size_specific_skus():
    body = """<main><span class="product-reference">0013/762</span>
        <label data-sku="size-7">7</label><label data-sku="size-8">8</label>
        <b class="product-price">€39,-</b></main>"""
    rows, _ = product(body)
    assert rows == [{"sku": "0013/762", "price": "39"}]


def test_international_product_numbers_and_discounted_prices():
    rows, _ = product("""<div>Bestellnummer 000127</div>
        <span itemprop="price" content="40,50 € 56 €">
          <span class="special-price"><b class="price">40,50 €</b></span><del>56 €</del></span>""")
    assert rows == [{"sku": "000127", "price": "40.50"}]
    rows, _ = product("""<table><tr><td>〈商品編號：M013〉</td>
        <td><strong>特價</strong><b>7 折</b><span>128</span><span>元</span></td></tr></table>""")
    assert rows == [{"sku": "M013", "price": "128"}]


def test_sale_with_matching_original_beats_stale_metadata_and_flags_conflict():
    body = """<main data-sku="SKU-17"><meta itemprop="price" content="100">
        <div class="product-price"><del>$100.00</del><ins>$69.00</ins></div></main>"""
    rows, report = product(body)
    assert rows[0]["price"] == "69.00"
    assert report["conflicting_fields"] == ["price"]
    assert report["field_sources"]["price"] == "visible"
    unrelated, _ = product(body.replace("$100.00", "$99.00"))
    assert unrelated[0]["price"] == "100"
    related = '<aside><div class="product-price"><del>$29.99</del><ins>$9.99</ins></div></aside>'
    mixed, _ = product(body.replace("</main>", related + "</main>"))
    assert mixed[0]["price"] == "69.00"


def test_json_product_events_are_scoped_and_never_execute_javascript():
    item = {"sku": "001", "price": 39, "availability": True}
    detail = {"event": "view_item", "ecommerce": {"currency": "USD", "items": [item]}}
    body = "<script>dataLayer.push(" + json.dumps(detail) + ");</script>"
    rows, report = product(body)
    assert rows == [{"sku": "001", "price": "39", "availability": "InStock"}]
    assert set(report["field_sources"].values()) == {"product_event"}
    for invalid in (
        body.replace("view_item", "add_to_cart"),
        body.replace('"price": 39', '"price": computePrice()'),
        body + body.replace('"price": 39', '"price": 44'),
        body.replace(json.dumps([item]), json.dumps([item, item])),
    ):
        rows, _ = product(invalid)
        assert not rows


def test_suggested_retail_price_and_sku_prefix():
    body = """<main><span class="product-sku">SKU-776</span><table>
      <tr><td>建議售價 900 元</td></tr><tr><td>特價 699 元</td></tr></table></main>"""
    rows, _ = product(body)
    assert rows == [{"sku": "SKU-776", "price": "699"}]


def test_offer_scope_disambiguates_identical_original_prices_in_related_cards():
    rows, report = product("""<main data-sku="Coat"><div itemscope itemtype="https://schema.org/Offer">
        <meta itemprop="price" content="219.99">
        <div><span class="original-price current-price">EUR219.99</span>
        <span class="current-price">EUR110.00</span></div></div>
        <aside><div><span class="original-price">EUR219.99</span>
        <span class="current-price">EUR153.99</span></div></aside></main>""")
    assert rows[0]["price"] == "110.00" and report["conflicting_fields"] == ["price"]


def test_corroboration_excludes_comments_hidden_content_and_recommendations():
    markup = linked({"@type": "Product", "sku": "Z019", "offers": {"price": "39", "availability": "InStock"}})
    text = "<div>$39.00</div><div>Z019</div><div>In stock</div>"
    rows, report = product(markup + "<body><main>" + text + "</main></body>")
    assert rows == [{"sku": "Z019", "price": "39", "availability": "InStock"}]
    assert report["source_counts"] == {"price": 2, "sku": 2, "availability": 2}
    for area in (
        "<div hidden>" + text + "</div>",
        "<aside>" + text + "</aside>",
        '<div class="recommended">' + text + "</div>",
        "<!--$39.00-->",
    ):
        _, report = product(markup + "<body>" + area + "</body>")
        assert set(report["source_counts"].values()) == {1}


def test_purchase_control_and_identity_agree_with_page_context():
    body = """<main><p>Product code - 00831</p>
    <div price="44890" name="Red" class="buy">Купить</div>
    <div price="34990" name="Blue" hidden>Купить</div></main>"""
    rows, _ = product(body.replace("<main>", '<main class="product-code-container">'))
    assert rows == [{"sku": "00831", "price": "44890", "availability": "InStock"}]


def test_same_price_in_different_currency_is_not_confirmation():
    markup = linked({"@type": "Product", "sku": "Z019", "offers": {"price": "39", "priceCurrency": "USD"}})
    _, report = product(markup + "<body><main>€39.00</main></body>")
    assert report["source_counts"]["price"] == 1
    _, report = product(markup + "<body><main>USD 39.00</main></body>")
    assert report["source_counts"]["price"] == 2
