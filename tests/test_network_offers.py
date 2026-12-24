"""Unrelated browser responses cannot supply a missing product offer."""

from copy import deepcopy

import pytest

from magic_scraper.page_extract import Page
from magic_scraper.page_sniper import apply_sniper_schema, parse_want_schema
from magic_scraper.page_sources import network_datasets


URL = "https://shop.test/product/green-bottle/"
WANT = parse_want_schema(["price", "sku", "availability"])
SUGGESTIONS = [{"id": "X", "price": 99, "availability": "InStock"}]
DETAIL = {"slug": "green-bottle", "name": "Green bottle", "code": "00081", "price": 49}


def project(page, path=URL):
    sources = [
        dict(url="https://shop.test/api/lookup", row_path="/meta/product/categories", rows=1, offset=0),
        dict(url="https://shop.test/search/suggestions", row_path="/products", rows=1, offset=1),
    ]
    network_datasets(page, path, sources, [{"slug": "kitchen"}] + SUGGESTIONS)
    return apply_sniper_schema(page.sections, WANT, kind="html", method=page.method)


def test_suggestions_and_product_categories_are_not_the_requested_offer():
    page = Page("html")
    result = project(page)
    assert page.sections["response_2"] == SUGGESTIONS
    assert not page.sections.get("records")
    assert set(result["missing_fields"]) == set(WANT)


def test_intentionally_requested_suggestions_are_still_available():
    page = Page("html")
    result = project(page, "https://shop.test/search/suggestions")
    assert result["matched_fields"]
    assert str(page.sections["records"][0]["price"]) == "99"


def test_recommendations_do_not_displace_explicit_product_markup():
    page = Page("html", sections={"product_details": [{"sku": "00081"}]})
    assert project(page)["selected_source"] == "product_details"
    assert page.sections["records"] == [{"sku": "00081"}]


def test_metadata_match_keeps_product_code_and_price_but_not_related_stock():
    from magic_scraper.page_sources import product_metadata, add_product_metadata

    doc = {"meta": {"micro_marking": {"product": deepcopy(DETAIL)}}}
    page = Page("html")
    match = product_metadata(doc, URL)
    add_product_metadata(page, [match, match])
    result = project(page)
    assert page.sections["records"] == [{"sku": "00081", "price": "49"}]
    assert result["field_basis"]["sku"] == "product_code"
    assert result["missing_fields"] == ["availability"]
    assert result["field_sources"]["price"] == "network_metadata"
    other = Page("html")
    add_product_metadata(other, [match, dict(match, price="51")])
    assert not other.sections.get("product_details")


@pytest.mark.parametrize("change", [{"slug": "another"}, {"price": 0}, {"code": True}, {"price": "from 19"}])
def test_metadata_mismatch_or_bad_price_is_rejected(change):
    from magic_scraper.page_sources import product_metadata

    product = dict(DETAIL, **change)
    assert not product_metadata({"meta": {"micro_marking": {"product": product}}}, URL)
