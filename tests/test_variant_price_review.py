"""A displayed minimum identifies an offer, without selecting a child or seller."""

import json

from magic_scraper.page_extract import extract_page, selectors


def extract(item, body, query=""):
    page = extract_page(
        f'<script type="application/ld+json">{json.dumps(item)}</script><main>{body}</main>',
        "https://shop.test/bag" + query,
        {"content-type": "text/html"},
        selectors("", {}, ""),
    )
    return page.sections["product_details"][0], page.sections["product_evidence"][0]


GROUP = {
    "@type": "ProductGroup",
    "url": "/bag",
    "productGroupID": "B-42",
    "hasVariant": [
        {
            "@type": "Product",
            "sku": sku,
            "url": "/bag?size=" + sku,
            "offers": {"price": price, "priceCurrency": "EUR"},
        }
        for sku, price in [("Large", 30), ("Small", 20)]
    ],
}
FROM = '<span class="sku">B-42</span><p>From €20.00</p>'


def test_parent_and_lowest_variant_are_distinct_from_a_selected_variant():
    event = '<script>dataLayer.push({"event":"view_item","ecommerce":{"items":[{"price":17}]}});</script>'
    row, evidence = extract(GROUP, FROM + event)
    assert (row["sku"], row["price"]) == ("B-42", "20.00")
    assert evidence["basis"] == {"price": "displayed_from", "sku": "product_group_id"}
    assert evidence["minimum_offer"] == {
        "price": "20.00",
        "price_currency": "EUR",
        "scope": "variants",
        "product_group_id": "B-42",
        "variant_sku": "Small",
    }
    assert evidence["observations"]["price"]["product_event"] == "17"
    assert evidence["conflicts"] == ["price"]
    selected, evidence = extract(GROUP, "", "?size=Large")
    assert (selected["sku"], selected["price"]) == ("Large", "30")
    assert "minimum_offer" not in evidence


def test_tied_minimum_does_not_identify_a_single_variant_or_supply_a_missing_sku():
    large, small = GROUP["hasVariant"]
    tied = dict(small, sku="Medium", url="/bag?size=Medium")
    group = dict(GROUP, hasVariant=[small, large, tied])
    row, evidence = extract(group, "<p>From €20.00</p>")
    assert "sku" not in row and "variant_sku" not in evidence["minimum_offer"]
    assert evidence["minimum_offer"]["product_group_id"] == "B-42"
    assert "minimum_offer" not in extract(group, FROM.replace("B-42", "B-43"))[1]


ITEM = {
    "@type": "Product",
    "sku": "A7",
    "offers": {
        "@type": "AggregateOffer",
        "priceCurrency": "BYN",
        "lowPrice": "13.50",
        "highPrice": "18",
        "offerCount": 2,
    },
}
SHOPS = """
<ul><li data-shopid="8" data-productid="A7"><span class="seller-name">East</span>
<span class="price">18,00 б.р.</span></li>
<li data-shopid="5"><span class="store__name">West:</span><span class="store__price">13,50 б.р.</span>
<button data-ajaxurl="/contact?shopid=5&amp;productid=A7"></button></li></ul>
"""


def test_merchant_must_confirm_both_range_ends_and_the_same_product():
    row, evidence = extract(ITEM, SHOPS)
    assert (row["sku"], row["price"], row["high_price"]) == ("A7", "13.50", "18")
    assert evidence["basis"]["price"] == "range_minimum"
    assert evidence["observations"]["price"] == {"json_ld": "13.50", "merchant_row": "13.50"}
    assert evidence["minimum_offer"]["merchant"] == "West"
    assert evidence["minimum_offer"]["merchant_id"] == "5"
    for change in (
        SHOPS.replace("productid=A7", "productid=B7"),
        SHOPS.replace("shopid=5", "shopid=8"),
        SHOPS.replace("18,00", "19,00"),
        SHOPS.replace("б.р.", "EUR"),
        SHOPS.replace("<ul>", "<ul hidden>"),
    ):
        other, evidence = extract(ITEM, change)
        assert other == row
        assert "minimum_offer" not in evidence
        assert "merchant_row" not in evidence["observations"]["price"]
