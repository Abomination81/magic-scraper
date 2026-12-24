import pytest

from magic_scraper.page_extract import extract_html, extract_page, selectors
from magic_scraper.static_projection import try_projection

URL = "https://catalog.invalid/list?page=1"


def compare(html, row, fields, next_selector=""):
    selection = selectors(row, fields, next_selector)
    expected = extract_html(html, URL, selection)
    page = try_projection(html, URL, selection)
    assert page is not None
    assert page.kind == "html" and page.method == "css"
    assert page.sections == {"records": expected.sections["records"]}
    assert page.title == expected.title
    assert page.next_url == expected.next_url
    assert page.next_htmx == expected.next_htmx
    assert page.empty_selector_offsets == expected.empty_selector_offsets
    assert page.warnings == expected.warnings
    return page


def test_catalog_rows_base_entities_and_redaction():
    html = """
    <!doctype html><title> Café &amp; tea </title><base href="/items/">
    <aside><article class="product">Sponsored</article></aside>
    <main>
      <article class="product  new">
        <a class="detail" data-sku="1&amp;2" href="tea?token=private&amp;v=3#key=private">
          旅行 <b>mug</b>   <em> &amp; cup </em>
        </a>
        <img data-src="//cdn.invalid/t.jpg">
      </article>
      <article class="product"></article>
      <article class="product"><a class="detail" href="javascript:void(0)">Other</a></article>
    </main>
    <a rel="next" href="?page=2&amp;sort=asc">Next</a>
    """
    page = compare(
        html,
        "main > article.product",
        {
            "sku": "a.detail::attr(data-sku)",
            "name": "a.detail::text",
            "url": "a.detail::attr(href)",
            "image": "img::attr(data-src)",
        },
        'a[rel="next"]',
    )
    assert page.title == "Café & tea"
    assert page.sections["records"][0]["url"] == (
        "https://catalog.invalid/items/tea?token=%5BREDACTED%5D&v=3#key=%5BREDACTED%5D"
    )
    assert page.empty_selector_offsets == [1]
    assert page.next_url == "https://catalog.invalid/items/?page=2&sort=asc"


def test_hidden_nodes_fragments_and_field_scope():
    html = """
    <article class="Row">case mismatch</article>
    <section hidden><article class="row">hidden row</article></section>
    <article class="row   match" data-flag>
      A <span aria-hidden="TrUe" hidden><b hidden>hidden</b></span>
      <style>ignored</style><script>ignored</script><template>ignored</template>
      <noscript>ignored</noscript><svg><text>ignored</text></svg>
      <b style="color:red; DISPLAY : none !important">ignored</b>
      <b style="visibility: hidden">ignored</b>
      <b class="match">B  &amp; C</b> &nbsp; <i>D</i>
    </article>
    """
    page = compare(
        html,
        ".row",
        {
            "text": "::text",
            "first": ".match",
            "class": "::attr(class)",
            "flag": "::attr(data-flag)",
        },
    )
    assert page.sections["records"] == [
        {"text": "A B  & C D", "first": "B  & C", "class": "row match", "flag": ""}
    ]


@pytest.mark.parametrize(
    "link, query",
    [
        ('<link rel="alternate NEXT" href="?p=2">', ""),
        ('<li class="next"><a href="/next">More</a></li>', ""),
        ('<a class="next" href="#ignored">Next</a>', ""),
        ('<button disabled hx-get="/next">More</button>', "button"),
        ('<a aria-disabled="true" href="?p=2">Next</a>', "a"),
        ('<button data-hx-get="/fragment">More</button>', "button"),
        ('<a rel="NEXT" href="?p=2">Next</a>', 'a[rel="next"]'),
        ('<a rel="next" href="?p=2">Next</a>', "#other"),
    ],
)
def test_pagination(link, query):
    compare(f"<article>Item</article>{link}", "article", {"name": "::text"}, query)


@pytest.mark.parametrize(
    "row, fields, query, html",
    [
        ("", {"name": "b"}, "", ""),
        ("article", {}, "", ""),
        ("article:nth-child(2)", {"name": "b"}, "", ""),
        ("article", {"name": "b, i"}, "", ""),
        ("article", {"name": "b"}, "a:has(img)", ""),
        ("article", {"name": "b"}, "", "<nav><a href='/2'>Next page</a></nav>"),
        ("article", {"name": "b"}, "", "<script>ignored</script>"),
        ("article", {"name": "b"}, "", "<div id='search-results'></div>"),
    ],
)
def test_unsupported_projection_defers_to_full_extraction(row, fields, query, html):
    assert try_projection(html, URL, selectors(row, fields, query)) is None


def test_row_limit_includes_empty_matches():
    page = try_projection("<p></p>" + "<p>x</p>" * 10_000, URL, selectors("p", {"x": "::text"}, ""))
    assert len(page.sections["records"]) == 9999
    assert page.empty_selector_offsets == [0]
    assert page.warnings == ["selector_row_limit", "empty_selector_rows"]


def test_character_limit_counts_json_escaping_and_unicode():
    value = 'é"' * 100_000
    page = try_projection(f"<p>{value}</p>" * 14, URL, selectors("p", {"x": "::text"}, ""))
    assert len(page.sections["records"]) == 13
    assert page.warnings == ["selector_row_limit"]


def test_plain_origin_url_optimization_preserves_validation_and_scrubbing():
    paths = [
        "https://catalog.invalid/items/123",
        "https://catalog.invalid/items/123?token=private",
        "https://catalog.invalid/items/123#key=private",
        "https://user@catalog.invalid/items/123",
        "https://catalog.invalid/" + "a" * 8000,
        "/items/../detail",
    ]
    html = "".join(f'<a href="{path}">Item</a>' for path in paths)
    compare(html, "a", {"name": "::text", "link": "::attr(href)"})


def test_implicit_table_container_does_not_lose_rows():
    html = "<table><tr><td>Item</td></tr></table>"
    assert try_projection(html, URL, selectors("table > tr", {"x": "td"}, "")) is None


def assert_fallback(html, row="h1", fields=None):
    selection = selectors(row, fields or {"name": "::text"}, "")
    headers = {"content-type": "text/html"}
    expected = extract_page(html, URL, headers, selection)
    actual = extract_page(html, URL, headers, selection, fast_css=True)
    assert not actual.fast_css
    assert actual == expected
    return actual


@pytest.mark.parametrize(
    "markup",
    [
        '<a href="/a">unclosed',
        '<a href="/a">outer<a href="/b">inner</a></a>',
        '</a><a href="/b">out of order',
        '<A title=">" href="/a"/>tail</a>',
        '<p><a href="/a">first</p>reopened</a>',
    ],
)
def test_malformed_anchors_keep_full_parser_rows(markup):
    assert_fallback(markup, "a[href]", {"label": "::text", "url": "::attr(href)"})


def test_ordinary_navigation_and_valid_embedded_data_stay_projected():
    html = """
    <nav><a title="1 > 0" href="/shop">Shop</a>
    <a aria-label="Catalog" href="/all">Next <script>ignored</script></a></nav>
    <script type="application/ld+json">{"name":"item"};</script>
    <script id="__NUXT_DATA__">invalid</script>
    <h1>Shop <span hidden>unused</span>items</h1>
    """
    page = compare(html, "h1", {"name": "::text"})
    assert page.sections == {"records": [{"name": "Shop items"}]}
    assert not page.next_url


@pytest.mark.parametrize(
    "markup, htmx",
    [
        ('<nav><a href="/2"><b>Next</b> page »</a></nav>', False),
        ('<nav><a href="/2" aria-label="Next 2 of 5">Go</a></nav>', False),
        ('<nav><a href="/2">Next <script>unused</script>page</a></nav>', False),
        ('<nav><a href="/2">Next <ruby><rt>annotation</rt></ruby> page</a></nav>', False),
        ('<button hx-get="/2">Load more results</button>', True),
        ('<a data-hx-get="/2">Show more items</a>', True),
    ],
)
def test_navigation_labels_preserve_pagination(markup, htmx):
    page = assert_fallback("<h1>Item</h1>" + markup)
    assert page.next_url == "https://catalog.invalid/2"
    assert page.next_htmx is htmx


@pytest.mark.parametrize(
    "markup, warning",
    [
        ('<script type="application/json">NaN</script>', "invalid_embedded_json"),
        ('<section hidden><script id="__NEXT_DATA__">{</script></section>', "invalid_embedded_json"),
        ('<template><script type="application/json">{</script></template>', "invalid_embedded_json"),
        ('<script type="application/ld+json">{"gtin8":01234567}</script>', "repaired_json_ld_gtin"),
        ("<table></table>" * 51, "table_limit"),
        ("<table><tr>" + "<td>x</td>" * 1025 + "</tr></table>", "table_1_invalid_or_excessive_spans"),
    ],
)
def test_projection_preserves_diagnostics(markup, warning):
    page = assert_fallback("<h1>Item</h1>" + markup)
    assert warning in page.warnings


@pytest.mark.parametrize(
    "markup",
    [
        "<noscript><h1>hidden</h1></noscript><h1>visible</h1>",
        "<h1><span hidden/>visible</h1>",
        "<h1>visible<ruby><rt>annotation</rt></ruby></h1>",
    ],
)
def test_visibility_when_trees_disagree(markup):
    assert assert_fallback(markup).sections["records"] == [{"name": "visible"}]


def test_hidden_tables_do_not_trigger_diagnostics():
    compare("<h1>Item</h1><div hidden>" + "<table></table>" * 51 + "</div>", "h1", {"name": "::text"})


def test_scripted_empty_selection_preserves_render_signals():
    page = assert_fallback('<div id="app"></div><script>init()</script>')
    assert page.needs_browser and page.empty_app_root == "app"


def test_link_budget_counts_visible_targets():
    links = "".join(f'<a href="/{n}">link</a>' for n in range(5000))
    page = assert_fallback("<h1>Item</h1>" + links)
    assert page.warnings == ["link_limit"]
    compare(f"<h1>Item</h1><section hidden>{links}</section>", "h1", {"name": "::text"})


def test_invalid_script_outside_embedded_scan_budget_does_not_force_fallback():
    html = "<h1>Item</h1>" + "<script></script>" * 300 + '<script type="application/json">{</script>'
    assert compare(html, "h1", {"name": "::text"}).warnings == []
