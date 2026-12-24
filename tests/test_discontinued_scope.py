"""A sale-ended notice applies only to its own product."""

import pytest

from magic_scraper.page_extract import extract_page, selectors


NOTICE = '<div class="product-end">Predaj produktu skončil</div>'


def extract(body):
    markup = """<script type="application/ld+json">
      {"@type":"Product","name":"Lamp","sku":"A001",
       "offers":{"price":"12","priceCurrency":"EUR","availability":"OutOfStock"}}
      </script>"""
    page = extract_page(
        markup + f"<main>{body}</main>",
        "https://shop.test/lamp",
        {"content-type": "text/html"},
        selectors("", {}, ""),
    )
    return page.sections["product_details"][0], page.sections["product_evidence"][0]


@pytest.mark.parametrize(
    "body",
    [
        f'<article data-sku="A001"><h1>Lamp</h1></article><article data-sku="B002">{NOTICE}</article>',
        f'<h1>Lamp</h1><article data-sku="B002">{NOTICE}</article>',
        f'<article data-sku="A001"><h1>Lamp</h1><section data-sku="B002">{NOTICE}</section></article>',
        '<h1>Lamp</h1><div role="alert"><span data-asin="B002">Product discontinued</span></div>',
        f"<article><h1>Lamp</h1></article><article><h2>Bulb</h2>{NOTICE}</article>",
        f'<div data-sku="A001"><h1>Lamp</h1><article>{NOTICE}</article></div>',
    ],
)
def test_other_item_notice_keeps_price(body):
    item, facts = extract(body)
    assert item["price"] == "12"
    assert item["price_currency"] == "EUR"
    assert "price_excluded" not in facts


@pytest.mark.parametrize(
    "body",
    [
        f'<article data-sku="B002"></article><article data-sku="A001"><h1>Lamp</h1>{NOTICE}</article>',
        f"<article><h1>Lamp</h1>{NOTICE}</article>",
        f'<h1>Lamp</h1><article data-sku="A001">{NOTICE}</article>',
    ],
)
def test_selected_item_notice_excludes_stale_price(body):
    item, facts = extract(body)
    assert item["sku"] == "A001"
    assert "price" not in item and "price_currency" not in item
    assert facts["price_excluded"] == "discontinued"
    assert facts["observations"]["price"] == {"json_ld": "12"}


@pytest.mark.parametrize(
    "notice",
    [
        '<span class="definitively_unavailable_eol">Non più acquistabile</span>',
        '<div class="product-status">No longer for sale</div>',
        NOTICE,
    ],
)
def test_sold_out_and_end_of_sale_are_separate_facts(notice):
    item, facts = extract(f'<h1>Lamp</h1><span class="product-price">€12</span>{notice}')
    assert item["sale_status"] == "Discontinued"
    assert item["availability"] == "OutOfStock"
    assert "price" not in item
    assert facts["observations"]["price"]["json_ld"] == "12"
    assert facts["observations"]["availability"] == {"json_ld": "OutOfStock"}
    assert facts["observations"]["sale_status"] == {"visible": "Discontinued"}


@pytest.mark.parametrize(
    "notice",
    [
        '<span class="temporary_unavailable">Non più acquistabile</span>',
        '<div class="product-status">Temporarily out of stock</div>',
        '<article data-sku="X001"><span class="definitively_unavailable_eol">Non più acquistabile</span></article>',
        '<span hidden class="definitively_unavailable_eol">Non più acquistabile</span>',
    ],
)
def test_temporary_or_unrelated_notice_keeps_amount(notice):
    item, _ = extract(f"<h1>Lamp</h1>{notice}")
    assert "sale_status" not in item
    assert item["price"] == "12"
