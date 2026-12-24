"""Selection priority, node identity and scope must survive indexing."""

import pytest
from bs4 import BeautifulSoup

from magic_scraper.page_extract import extract_html, selectors
from magic_scraper.page_index import ProductIndex
from magic_scraper.page_sniper import apply_sniper_schema, parse_want_schema


@pytest.mark.parametrize(
    "css",
    [
        ".sku, .product-sku, [data-sku]",
        "#itemNumber, .product-code, [data-qa-qualifier='product-reference']",
        ".pricing .gtmActualPrice, #price-list > li.price:not(.price-tax)",
        ".current-price, .price.has-type > strong, [class$='-currentprice']",
        ".product-info-main .stock:is(.available,.unavailable)",
        ".product-info li, [role='alert']",
        ":is(button, a):not([disabled])",
        'form[action*="BASKET" i], form[action*="cart" i]',
    ],
)
def test_product_scope_order_duplicates_and_limits(css):
    soup = BeautifulSoup(
        """<b class="sku">outside</b><main class="product-info-main product-info">
        <div class="sku sku" data-sku="D">D</div><i class="product-sku">D</i>
        <b id="itemNumber" class="product-code">E</b><span data-qa-qualifier="product-reference">F</span>
        <ul id="price-list"><li class="price price-tax">8</li><li class="price">9</li></ul>
        <div class="pricing"><em class="gtmActualPrice">7</em></div>
        <div class="price has-type"><strong>2</strong></div><b class="x cost-currentprice">3</b>
        <span class="stock available">Yes</span><i class="stock unavailable">No</i>
        <div role="alert"></div><a></a><button disabled></button><button></button>
        <form action="/basket"></form><form action="/CART"></form>
        </main><div class="current-price">outside</div>""",
        "lxml",
    )
    index = ProductIndex(soup.main)
    for limit in (1, 2, 30):
        expected = soup.main.select(css, limit=limit)
        assert expected
        assert [id(node) for node in index.select(css, limit=limit)] == [id(node) for node in expected]


@pytest.mark.parametrize(
    "markup,custom,path",
    [
        (
            '<nav><a href="/nav">Next</a></nav><a class="next" href="/class">B</a>'
            '<link rel="prev NEXT" href="/rel">',
            "",
            "/rel",
        ),
        (
            '<nav><a href="/nav">Next</a></nav><li class="next"><span><a href="/list">B</a></span></li>',
            "",
            "/list",
        ),
        ('<a href="/not-nav">Next</a><a aria-label="NEXT PAGE" href="/aria"></a>', "", "/aria"),
        ('<a href="/ordinary">Next</a><button hx-get="/more">Load more items</button>', "", "/more"),
        ('<a rel="next" href="/rel"></a><a id="custom" href="/manual"></a>', "#custom", "/manual"),
        ('<a rel="next" href="/rel"></a>', "#missing", ""),
    ],
)
def test_custom_navigation_priority_and_empty_signals(markup, custom, path):
    base = "https://fixtures.invalid"
    body = markup + '<div role="feed"></div><script>var x=1;</script>'
    page = extract_html(body, base, selectors("", {}, custom))
    assert page.next_url == (base + path if path else "")
    assert "unpopulated_results_container" in page.warnings and page.needs_browser


def test_unrelated_links_are_not_missing_product_rows():
    links = [
        {"url": "https://fixtures.invalid/catalog", "text": "Products"},
        {"url": "https://fixtures.invalid/", "text": "Home"},
    ]
    sections = {"links": links}
    report = apply_sniper_schema(
        sections, parse_want_schema(["price", "sku", "availability"]), method="", kind="html"
    )
    assert report["selected_source"] == "" and not report.get("excluded_rows")
    assert report["missing_fields"] == ["price", "sku", "availability"]
    by_url = apply_sniper_schema(sections, parse_want_schema(["url"]), method="", kind="html")
    assert by_url["selected_source"] == "links" and len(sections["records"]) == 2
