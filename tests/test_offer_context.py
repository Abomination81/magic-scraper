"""Product prices and availability have to describe the selected item."""

import json

import pytest

from magic_scraper.page_extract import extract_page, selectors
from magic_scraper.page_sniper import apply_sniper_schema, parse_want_schema


def offer(data, html="", url="https://shop.test/view"):
    script = '<script type="application/ld+json">' + json.dumps(data) + "</script>" if data else ""
    page = extract_page(
        "<html><head>" + script + "</head><body>" + html + "</body></html>",
        url,
        {"content-type": "text/html"},
        selectors("", {}, ""),
    )
    summary = apply_sniper_schema(
        page.sections, parse_want_schema(["price", "sku", "availability"]), method=page.method, kind=page.kind
    )
    rows = page.sections.get("records", [])
    assert len(rows) <= 1
    return rows[0] if rows else {}, summary, page.sections


def test_range_has_explicit_basis_and_image_identifier_must_match():
    item = {
        "@type": "Product",
        "image": "https://cdn.test/products/83575/front.jpg",
        "offers": {
            "@type": "AggregateOffer",
            "priceCurrency": "CAD",
            "lowPrice": "14.95",
            "highPrice": "99",
            "offerCount": 3,
        },
    }
    row, report, sections = offer([item], url="https://store.test/hat-83575.html")
    assert row == {"price": "14.95", "availability": "InStock", "sku": "83575"}
    assert report["field_basis"]["price"] == "range_minimum"
    assert sections["product_details"][0]["high_price"] == "99"
    other, _, _ = offer(item, url="https://store.test/hat-01234.html")
    assert "sku" not in other


def test_nested_price_range_honors_sale_not_list():
    def sales(n):
        return {"sales": {"value": n, "currency": "ARS"}, "list": {"value": 12000}}

    item = {
        "@type": "Product",
        "sku": "X",
        "offers": {"@type": "AggregateOffer", "lowprice": sales(3000), "highprice": sales(4200)},
    }
    row, _, _ = offer(item)
    assert row["price"] == "3000"
    item["offers"]["highprice"]["sales"]["currency"] = "USD"
    row, _, _ = offer(item)
    assert "price" not in row


def test_active_event_offer_not_recommendations():
    event = {
        "@type": "Event",
        "url": "/view",
        "offers": {
            "@type": "AggregateOffer",
            "lowPrice": "4800",
            "highPrice": "4800",
            "priceCurrency": "CLP",
        },
    }
    row, _, _ = offer([event], '<a href="/reserve" id="buy-btn">Comprar</a>')
    assert row == {"price": "4800", "availability": "InStock"}
    unrelated, _, _ = offer([dict(event, url="/other")], '<a href="/reserve" id="buy-btn">Comprar</a>')
    assert not unrelated


def test_ex_tax_and_gross_stay_distinct():
    markup = """<main data-sku="A34"><div class="notax">bez DPH <span class="price">10,95 €</span></div>
                <div class="tax">s DPH <span class="price">13,14 €</span></div></main>"""
    row, report, _ = offer(None, markup)
    assert row["price"] == "10.95" and report["field_basis"]["price"] == "excluding_tax"


def test_visible_from_price_must_be_a_real_offer():
    item = {
        "@type": "Product",
        "sku": "boots",
        "offers": [{"price": n, "priceCurrency": "EUR"} for n in [55, 48, 85]],
    }
    row, report, _ = offer(item, "<span>From €55.00</span><del>€85</del>")
    assert row["price"] == "55.00" and report["field_basis"]["price"] == "displayed_from"
    for label in ("From €1.00", "From $55.00", "<aside>From €55</aside>", "From €55.00 per month"):
        other, _, _ = offer(item, "<span>" + label + "</span>")
        assert "price" not in other


def test_bid_replaces_starting_amount_but_keeps_both_observations():
    item = {
        "@type": "Product",
        "sku": "LOT39",
        "offers": {"@type": "Offer", "price": 15, "priceCurrency": "USD"},
    }
    body = """<section class="biddingBox"><h3>Estimate $140 - $180</h3><div class="status"><span>$48</span><b>3 bids</b></div>
       <span>Starting price $15</span></section><aside><span>$75</span><b>9 bids</b></aside>"""
    row, report, sections = offer(item, body)
    assert row["price"] == "48" and report["field_basis"]["price"] == "current_bid"
    assert sections["product_evidence"][0]["observations"]["price"] == {"json_ld": "15", "visible": "48"}


def test_marketplace_offer_must_link_to_the_exact_listing():
    url = "https://www.amazon.test/dp/A012345678"
    html = """<a href="/gp/offer-listing/B012345678/">$1.00</a>
            <a href="/gp/offer-listing/A012345678/ref=xyz"><span>New (4) from</span><span>$12.50</span></a>"""
    row, _, _ = offer(None, html, url)
    assert row == {"sku": "A012345678", "price": "12.50", "availability": "InStock"}


def test_sku_identifier_ignores_impression_tracking():
    html = """<div data-zone-data='{"skuId":"471693","show-uid":"11111111"}'></div><meta itemprop="price" content="38">"""
    row, report, sections = offer(None, html, "https://shop.test/product/box/471693?show-uid=11111111")
    assert row["sku"] == "471693"
    assert report["field_sources"]["sku"] == "sku_attribute"
    assert report["field_basis"]["sku"] == "attribute_and_url"
    assert report["source_counts"]["sku"] == 1
    assert sections["product_evidence"][0]["observations"]["sku"] == {"sku_attribute": "471693"}


def test_sku_attribute_requires_path_match_and_counts_independent_text_once():
    markup = '<div data-sku-id="471693"></div><meta itemprop="price" content="38">'
    row, _, _ = offer(None, markup, "https://shop.test/product/box/888888")
    assert "sku" not in row
    row, report, sections = offer(None, markup + "<p>471693</p>", "https://shop.test/product/box/471693")
    assert row["sku"] == "471693"
    assert report["source_counts"]["sku"] == 2
    assert sections["product_evidence"][0]["observations"]["sku"] == {
        "sku_attribute": "471693",
        "visible_text": "471693",
    }


@pytest.mark.parametrize("text,expected", [("NOT SOLD", "InStock"), ("SOLD", "OutOfStock")])
def test_listing_condition_is_explicit(text, expected):
    row, _, _ = offer(None, f'<span itemprop="price">£2.50</span><span itemprop="availability">{text}</span>')
    assert row["availability"] == expected


def test_current_price_and_localized_labels():
    html = """<div class="product-info"><ul><li><strong>Šifra:</strong> 0015</li>
       <li>Razpoložljivost: Dobavljivo</li></ul><ul id="price-list">
       <li class="price"><span>28.00€</span></li><li class="price-tax">22€</li></ul></div>"""
    row, _, _ = offer(None, html)
    assert row == {"sku": "0015", "price": "28.00", "availability": "InStock"}


def test_store_reservation_does_not_mean_available_to_order():
    item = {"@type": "Product", "sku": "A01", "offers": {"price": 20, "availability": "InStock"}}
    html = '<li class="availability-box__item">Momentálne nie je možné produkt kúpiť, ale je možné ho rezervovať</li>'
    row, report, _ = offer(item, html)
    assert row["availability"] == "OutOfStock" and "availability" in report["conflicting_fields"]


def test_main_stock_banner_ignores_alerts_and_related_offers():
    item = {"@type": "Product", "sku": "T-4", "offers": {"price": 11}}
    html = """<div class="product-info-main">
        <div class="stock unavailable"><p class="available stock unavailable">Out of stock</p>
        <span>Temporarily Out of Stock</span></div>
        <div class="product alert stock">Notify me when in stock</div>
        <aside><div class="stock available">In stock</div></aside>
        <div class="stock available" hidden>In stock</div></div>"""
    assert offer(item, html)[0]["availability"] == "OutOfStock"
    assert "availability" not in offer(item, html.replace('class="stock unavailable"', "hidden"))[0]


def test_group_stock_needs_agreement_and_the_current_group():
    def variant(code, price, availability):
        return {
            "@type": "Product",
            "sku": code,
            "url": "/view?size=" + code,
            "offers": {"priceCurrency": "EUR", "price": price, "availability": availability},
        }

    variants = [variant("S", 19, "InStock"), variant("L", 24, "InStock")]
    group = {"@type": "ProductGroup", "url": "/view", "hasVariant": variants}
    body = (
        '<div class="product-buy-widget"><p class="product-detail-price">\nfrom\n19,00 €\n</p>'
        '<span class="sku">P-09</span></div><p>From 24,00 €</p>'
    )
    row, report, _ = offer(group, body)
    assert row == {"sku": "P-09", "price": "19.00", "availability": "InStock"}
    assert report["field_basis"] == {"availability": "all_variants", "price": "displayed_from"}
    assert "availability" not in offer(group, body, "https://shop.test/other")[0]
    for status in ("OutOfStock", ""):
        variants[1]["offers"]["availability"] = status
        assert "availability" not in offer(group, body)[0]
    variants[1]["offers"]["availability"] = "OutOfStock"
    row, _, _ = offer(group, "", "https://shop.test/view?size=L")
    assert row == {"price": "24", "sku": "L", "availability": "OutOfStock"}
    variants[0]["offers"]["availability"] = "OutOfStock"
    assert offer(group, body)[0]["availability"] == "OutOfStock"
    variants[1]["offers"]["priceCurrency"] = "USD"
    assert "price" not in offer(group, body)[0]
    variants[1]["offers"]["priceCurrency"] = "EUR"
    assert "price" not in offer(group, body.replace("19,00", "24,00"))[0]


def test_placeholder_price_needs_explicit_unavailability():
    item = {"@type": "Product", "sku": "Z1", "offers": {"price": 0, "availability": "OutOfStock"}}
    row, _, _ = offer(item, '<div class="product_page_price">אינו במלאי</div>')
    assert row == {"sku": "Z1", "availability": "OutOfStock"}
    item["offers"]["availability"] = "InStock"
    row, _, _ = offer(item, "<div>Free</div>")
    assert row["price"] == "0"


def test_missing_or_failed_pages_cannot_earn_a_match():
    from examples.product_benchmark import page_results

    labels = {"ok": {"sku": ["P"]}, "missing": {}, "error": {"price": ["5"]}, "two": {"price": ["3"]}}
    results = {
        "ok": {"rows": 1, "output": {"sku": "P"}},
        "missing": {"rows": 0, "output": {}},
        "error": {"error": "TimeoutError", "output": {}},
        "two": {"rows": 2, "output": {}},
    }
    report = page_results(labels, results)
    assert report["exact"] == 1 and report["attempted"] == 4 and report["errors"] == 1
    assert report["fields"]["missing"] == 2
    with pytest.raises(ValueError):
        page_results(labels, {"ok": results["ok"]})


def test_offer_price_discount_badge_and_digit_grouping():
    obj = {
        "@type": "Product",
        "sku": "S",
        "offers": [{"priceCurrency": "CLP", "price": n} for n in (19000, 17000)],
    }
    row, report, _ = offer(obj, '<div class="offer-price">$17.000 <span>-10%</span></div>')
    assert row["price"] == "17000" and report["field_basis"]["price"] == "displayed_offer"


def test_classified_sidebar_requires_active_contact_and_listing_number():
    body = '<main><span id="detail-adno">55501</span><span class="product-price">€12</span></main>'
    for attrs, active in [("", True), ("disabled", False), ("hidden", False)]:
        row, _, _ = offer(
            None, body + f'<aside><button data-contact-btn="true" {attrs}>Contact</button></aside>'
        )
        assert ("availability" in row) == active


def test_image_cart_control_and_direct_stock():
    row, _, _ = offer(None, '<main data-sku="B773"><img id="addToCartButton" alt="Add to cart"></main>')
    assert row["availability"] == "InStock"
    price, _, _ = offer(
        None,
        '<main data-sku="B774"><div class="pricing"><span class="gtmActualPrice">17,10</span>'
        '<span class="available availability">Subito Disponibile</span></div></main>',
    )
    assert price == {"sku": "B774", "price": "17.10", "availability": "InStock"}


def test_group_selects_canonical_variant_and_shown_currency():
    def variant(key, usd, aud):
        return {
            "@type": "Product",
            "sku": key,
            "url": "/items/" + key,
            "offers": [
                {
                    "priceSpecification": {"price": amount, "priceCurrency": currency},
                    "availability": "InStock",
                }
                for amount, currency in ((usd, "USD"), (aud, "AUD"))
            ],
        }

    data = {"@type": "ProductGroup", "hasVariant": [variant("Navy", 29, 45), variant("Black", 26, 40)]}
    row, _, sections = offer(data, '<span class="price-is">$26.00</span>', "https://store.test/items/Black")
    assert row == {"price": "26.00", "sku": "Black", "availability": "InStock"}
    assert sections["product_details"][0]["price_currency"] == "USD"
    ambiguous, _, _ = offer(data, '<span class="price-is">$29.00</span>', "https://store.test/items/Black")
    assert "price" not in ambiguous


def test_unrestricted_price_and_card_price_are_not_conflated():
    data = {
        "@type": "Product",
        "sku": "D42",
        "offers": [{"price": p, "priceCurrency": "CLP"} for p in (225000, 199900)],
    }
    row, report, sections = offer(
        data,
        '<div class="offer-price price-tc">$199.900 <span>-18%</span></div>'
        '<div class="price-internet"><span itemprop="price">$225.000</span></div>',
    )
    assert row["price"] == "225000"
    assert report["field_basis"]["price"] == "public_offer"
    assert sections["product_details"][0]["conditional_price"] == "199900"


def test_edition_picker_does_not_establish_inventory():
    row, _, sections = offer(
        None,
        '<meta property="product:retailer_part_no" content="desk-book-combo">'
        '<meta property="product:price:amount" content="20.00"><form id="add-to-cart">'
        '<input name="attributes[1]" type="radio" checked><button class="add-to-cart">Add to cart</button></form>',
    )
    assert row == {"sku": "desk-book-combo", "price": "20.00"}
    assert sections["product_details"][0]["order_option"] == "configurable"


def test_discontinued_page_does_not_offer_a_stale_price():
    data = {
        "@type": "Product",
        "sku": "Z10",
        "offers": {"price": "39.95", "priceCurrency": "USD", "availability": "OutOfStock"},
    }
    row, _, sections = offer(
        data, '<span class="message_negative">This product has been discontinued.</span>'
    )
    assert row == {"sku": "Z10", "availability": "OutOfStock"}
    assert sections["product_evidence"][0]["observations"]["price"]["json_ld"] == "39.95"
    temporary, _, _ = offer(data, "<p>Temporarily sold out</p>")
    assert temporary["price"] == "39.95"


def test_item_number_still_readable_if_json_is_not_valid():
    row, _, _ = offer(
        None,
        '<script type="application/ld+json">{"sku":}</script><p class="product__sku">Item #: <span>00788</span></p>',
    )
    assert row == {"sku": "00788"}


def test_offer_variant_url_takes_priority_over_manufacturer_code():
    item = {
        "@type": "Product",
        "offers": [
            {"url": "/view", "price": 57, "sku": "5347", "mpn": "ABCD95", "priceCurrency": "EUR"},
            {"url": "/blue", "price": 45, "sku": "1000", "mpn": "ABCD70", "priceCurrency": "EUR"},
        ],
    }
    row, _, sections = offer(item, '<span class="product-code">ABCD95</span>')
    assert row == {"sku": "5347", "price": "57"}
    assert sections["product_details"][0]["mpn"] == "ABCD95"
    single = {"@type": "Product", "sku": "Model desktop", "mpn": "91500", "offers": {"price": "22"}}
    result, _, _ = offer(single, '<p class="product-code">91500</p>', "https://shop.test/products/91500")
    assert result["sku"] == "91500"


def test_selected_variant_id_and_sku_must_agree():
    group = {
        "@type": "ProductGroup",
        "hasVariant": [
            {"@id": str(i), "sku": "ABC" + str(i), "@type": "Product", "offers": {"price": cost}}
            for i, cost in [(5, 70), (6, 85)]
        ],
    }
    selected = (
        '<script type="application/json" data-selected-variant>{"id":6,"sku":"ABC6","price":8500}</script>'
    )
    row, _, _ = offer(group, selected, "https://shop.test/products/item?variant=6")
    assert row == {"price": "85", "sku": "ABC6"}
    mismatch, _, _ = offer(group, selected, "https://shop.test/products/item?variant=5")
    assert not mismatch


def test_purchase_volume_uses_tier_containing_one():
    html = """<main data-sku="7I"><div class="pricebook active"><div>
        <div class="range">1 – 12</div><div class="price">$ 15.00</div></div>
        <div><div class="range">13 - 24</div><div class="price">$ 10.00</div></div></div></main>"""
    row, report, _ = offer(None, html)
    assert row["price"] == "15.00" and report["field_basis"]["price"] == "single_unit_tier"
    other, _, _ = offer(None, html.replace("1 – 12", "2 – 12"))
    assert "price" not in other


@pytest.mark.parametrize("text,status", [("In stock", "InStock"), ("Out of stock", "OutOfStock")])
def test_primary_stock_text_survives_unrelated_product_grid(text, status):
    cards = '<li class="product-item"><div class="stock available">In stock</div></li>' * 25
    body = f'<main data-sku="PN4"><ul>{cards}</ul><div class="product-info-main"><div class="product-info-stock-sku"><div class="stock"><span>{text}</span></div></div></div></main>'
    assert offer(None, body)[0]["availability"] == status


def test_available_stock_requires_matching_entity_and_price():
    item = {
        "@type": "Product",
        "sku": "AB 12",
        "offers": {"price": 4, "priceCurrency": "USD", "availability": "BackOrder"},
    }
    controls = '<div data-sku="PREVIEW"></div><div class="product attribute sku"><div class="value">AB 12</div></div>'
    inventory = '<script>var product = {"sku":"AB 12","price":4,"currency":"USD","stock":2,"status":"In stock","productId":"42"};</script>'
    provider = {
        "*": {
            "Magento_Catalog/js/product/view/provider": {
                "data": {"items": {"42": {"id": 42, "is_salable": "1", "is_available": True}}}
            }
        }
    }
    markup = controls + '<script type="text/x-magento-init">' + json.dumps(provider) + "</script>" + inventory
    row, report, _ = offer(item, markup)
    assert row["availability"] == "InStock" and row["sku"] == "AB 12"
    assert report["conflicting_fields"] == ["availability"]
    assert report["field_basis"]["availability"] == "stock_and_sale_status"
    for changed in (
        markup.replace('"productId":"42"', '"productId":"129"'),
        markup.replace('"price":4', '"price":42'),
        markup.replace('"stock":2', '"stock":0'),
    ):
        assert offer(item, changed)[0]["availability"] == "BackOrder"
