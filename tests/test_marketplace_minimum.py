"""Only the verified selection can supply a separate new-offer minimum."""

import json

import pytest
from bs4 import BeautifulSoup

from magic_scraper.offer_prices import marketplace_minimum


SKU = "A012345678"
OTHER = "B987654321"
URL = f"https://www.amazon.test/dp/{SKU}"


def variant(message="3 Optionen ab 9,99 USD", raw="9.99", **fields):
    data = dict(offerType="newOffer", displayBlank=False, olpMessage=message, priceWithoutCurrencySymbol=raw)
    return {
        "dimensionValueState": "SELECTED",
        "defaultAsin": SKU,
        "slotsFetched": True,
        "slots": [{"metaData": {"key": "olp"}, "displayData": data}],
        **fields,
    }


def page(*options, **dimensions):
    state = {"sortedDimValuesForAllDims": {"color": list(options) or [variant()], **dimensions}}
    return BeautifulSoup(
        f"""<html><head><link rel="canonical" href="/example/dp/{SKU}"></head>
        <body><main>
          <div id="title_feature_div" data-csa-c-asin="{SKU}"><h1><span id="productTitle">Lamp</span></h1></div>
          <div id="buybox"><form id="addToCart"><input type="hidden" name="ASIN" value="{SKU}">
            <div id="availability">Currently unavailable</div>
          </form></div>
          <div id="twister_feature_div" data-csa-c-asin="{SKU}">
            <script type="a-state" data-a-state='{{"key":"other"}}'>{{}}</script>
            <script type="a-state" data-a-state='{{"key":"desktop-twister-sort-filter-data"}}'>
                {json.dumps(state)}
            </script>
          </div>
        </main></body></html>""",
        "lxml",
    )


@pytest.mark.parametrize(
    "message,raw,amount,currency,count",
    [
        ("12 opzioni da 109,00\xa0€", "109.0", "109.00", "EUR", 12),
        ("5 Optionen ab 8,59\xa0USD", "8.58765200052374450", "8.59", "USD", 5),
        ("7 Optionen ab 3,25 EUR", "3.245", "3.25", "EUR", 7),
    ],
)
def test_selected_minimum_preserves_display_precision_and_does_not_change_page(
    message, raw, amount, currency, count
):
    sibling = variant("2 Optionen ab 1,00 EUR", "1", defaultAsin=OTHER, dimensionValueState="AVAILABLE")
    soup = page(sibling, variant(message, raw), size=[variant(slots=[], slotsFetched=False)])
    before = str(soup)
    for scope in (soup, soup.main):
        assert marketplace_minimum(scope, URL, SKU) == {
            "marketplace_minimum": amount,
            "marketplace_currency": currency,
            "marketplace_offer_count": count,
        }
    assert str(soup) == before


@pytest.mark.parametrize(
    "selector,attribute,value",
    [
        ("link", "href", f"/dp/{OTHER}"),
        ("link", "href", f"https://other.test/dp/{SKU}"),
        ("link", "href", ""),
        ("#title_feature_div", "data-csa-c-asin", OTHER),
        ("#productTitle", "hidden", ""),
        ("input", "value", OTHER),
        ("#twister_feature_div", "data-csa-c-asin", OTHER),
        ("#twister_feature_div", "class", ["related"]),
        ("script:last-child", "data-a-state", '{"key":"another-state"}'),
        ("script:last-child", "src", "/external"),
    ],
)
def test_identity_and_source_must_be_confirmed(selector, attribute, value):
    soup = page()
    soup.select_one(selector)[attribute] = value
    assert marketplace_minimum(soup, URL, SKU) == {}


@pytest.mark.parametrize(
    "url,sku",
    [
        (URL, OTHER),
        (URL, None),
        ("https://amazon.de.invalid/dp/" + SKU, SKU),
        ("https://www.amazon.test/search", SKU),
        ("https://[invalid", SKU),
        ("", SKU),
    ],
)
def test_reject_wrong_marketplace_or_sku(url, sku):
    assert marketplace_minimum(page(), url, sku) == {}


def test_landing_asin_can_differ_but_cart_identifiers_must_agree():
    soup = page()
    landing = URL.replace(SKU, OTHER)
    assert marketplace_minimum(soup, landing, SKU)["marketplace_minimum"] == "9.99"
    soup.form.append(soup.new_tag("input", attrs={"name": "items[0.base][asin]", "value": OTHER}))
    assert marketplace_minimum(soup, landing, SKU) == {}


@pytest.mark.parametrize("requested", [SKU, OTHER])
def test_marketplace_only_projection_keeps_selected_item_uncertainty(requested):
    from magic_scraper.page_extract import extract_html, selectors
    from magic_scraper.page_sniper import apply_sniper_schema, parse_want_schema

    result = extract_html(str(page()), URL.replace(SKU, requested), selectors("", {}, ""))
    summary = apply_sniper_schema(
        result.sections, parse_want_schema(["marketplace_minimum"]), method=result.method, kind=result.kind
    )
    assert result.sections["records"] == [{"marketplace_minimum": "9.99"}]
    if requested != SKU:
        assert summary["conflicting_fields"] == ["marketplace_minimum"]
        assert summary["field_confidence"]["marketplace_minimum"] < 0.5
        assert summary["offer_context"]["requested_asin"] == requested
        assert summary["offer_context"]["selected_asin"] == SKU
    else:
        assert "conflicting_fields" not in summary


@pytest.mark.parametrize(
    "options",
    [
        [variant(), variant()],
        [variant(defaultAsin=OTHER)],
        [variant(dimensionValueState="AVAILABLE")],
        [variant(slotsFetched=False)],
        [variant(slots=variant()["slots"] * 2)],
        [variant(slots=[{"metaData": {"key": "price"}}])],
        [variant(slots=[None])],
        [variant(slots=[])],
        [None],
    ],
)
def test_unverified_or_ambiguous_selection(options):
    assert marketplace_minimum(page(*options), URL, SKU) == {}


def test_all_dimensions_must_agree_on_selection_and_offer():
    assert marketplace_minimum(page(size=[variant(defaultAsin=OTHER)]), URL, SKU) == {}
    assert marketplace_minimum(page(size=[variant("2 Optionen ab 9,99 USD")]), URL, SKU) == {}
    assert marketplace_minimum(page(size=[variant("3 Optionen ab 9,99 EUR")]), URL, SKU) == {}


@pytest.mark.parametrize(
    "changes",
    [
        {"offerType": "usedOffer"},
        {"displayBlank": True},
        {"olpMessage": "0 Optionen ab 9,99 USD"},
        {"olpMessage": "3 Optionen ab 9,99 $"},
        {"olpMessage": "3 Optionen ab 9,99 USD + 2,00 USD"},
        {"olpMessage": "3 Optionen ab 9,99 XYZ"},
        {"olpMessage": "3 Optionen ab 0,00 €", "priceWithoutCurrencySymbol": "0.00"},
        {"priceWithoutCurrencySymbol": "9.9849"},
        {"priceWithoutCurrencySymbol": "NaN"},
        {"priceWithoutCurrencySymbol": "1e9999999"},
        {"priceWithoutCurrencySymbol": 9.99},
    ],
)
def test_reject_unverified_minimum(changes):
    option = variant()
    option["slots"][0]["displayData"].update(changes)
    assert marketplace_minimum(page(option), URL, SKU) == {}


@pytest.mark.parametrize("payload", ["{", "null", "[]", "[" * 2000 + "]" * 2000])
def test_bad_state_fails_closed(payload):
    soup = page()
    soup.select_one("script:last-child").string = payload
    assert marketplace_minimum(soup, URL, SKU) == {}


def test_reject_duplicate_or_oversized_state():
    soup = page()
    script = soup.select_one("script:last-child")
    payload = script.string
    script.string = " " * 65536 + payload
    assert marketplace_minimum(soup, URL, SKU) == {}
    script.string = payload.replace('"defaultAsin":', f'"defaultAsin":"{OTHER}", "defaultAsin":')
    assert marketplace_minimum(soup, URL, SKU) == {}
    script.string = payload
    script.insert_after(BeautifulSoup(str(script), "html.parser").script)
    assert marketplace_minimum(soup, URL, SKU) == {}


def test_marketplace_fields_are_queryable_without_filling_featured_price_or_stock():
    from magic_scraper.page_extract import extract_html, selectors
    from magic_scraper.page_sniper import apply_sniper_schema, parse_want_schema

    html = str(page()).replace("<main>", '<main data-sku="' + SKU + '">')
    item = extract_html(html, URL, selectors("", {}, ""))
    details = item.sections["product_details"][0]
    assert "price" not in details and details["availability"] == "OutOfStock"
    assert details["marketplace_minimum"] == "9.99"
    want = ["marketplace_minimum", "marketplace_currency", "marketplace_offer_count"]
    report = apply_sniper_schema(item.sections, parse_want_schema(want), method=item.method, kind=item.kind)
    assert report["selected_source"] == "product_details"
    assert report["field_sources"] == dict.fromkeys(want, "variant_state")
    assert item.sections["records"] == [dict(zip(want, ["9.99", "USD", 3]))]
