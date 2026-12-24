"""A product detail panel and a list of suggested items can share display classes."""

import pytest
from test_product_release import read
from magic_scraper.keychain import read_result


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    from magic_scraper import keychain_results

    monkeypatch.setattr(keychain_results, "ROOT", tmp_path / "results")


PANEL = """<div class="product_main"><h1>Novel</h1>
<p class="price_color">£51.77</p><p class="instock availability">
<i class="icon-ok"></i> In stock (22 available)</p></div>"""


async def test_detail_stock_and_price_are_bound_to_heading_and_do_not_invent_sku():
    extras = """<table><tr><th>UPC</th><td>917718</td></tr></table>
    <article><h2>Another item</h2><p class="price_color">£9.99</p><p class="availability">Sold out</p></article>"""
    r = await read(PANEL + extras, want=["price", "sku", "availability", "price_currency"])
    assert r["preview"]["records"] == [{"price": "51.77", "price_currency": "GBP", "availability": "InStock"}]
    assert r["sniper"]["missing_fields"] == ["sku"]
    assert (await read_result(r["run_id"], replay=True))["status"] == "unchanged"


@pytest.mark.parametrize(
    "html",
    [
        PANEL + PANEL,
        PANEL.replace("22 available", "0 available"),
        PANEL.replace("£51.77", "£5 or £19"),
        PANEL.replace("<h1>Novel</h1>", ""),
        PANEL.replace('class="price_color"', 'hidden class="price_color"'),
        f"<aside>{PANEL}</aside>",
    ],
)
async def test_ambiguous_or_secondary_price_does_not_become_an_offer(html):
    r = await read(html, want=["price", "sku", "availability"])
    assert not r.get("sections", {}).get("records")


PICKER = """<div class="product-info__variant-picker"><variant-picker>
<script type="application/json" data-variant>{"id":7,"sku":"0007"}</script>
</variant-picker></div>"""
GROUP = """<script type="application/ld+json">{"@type":"ProductGroup","url":"/product","hasVariant":[
{"@type":"Product","@id":"/product?variant=7#variant","sku":"0007","offers":{"price":"24.95","priceCurrency":"USD","availability":"InStock","url":"https://shop.test/product?variant=7"}},
{"@type":"Product","@id":"/product?variant=8#variant","sku":"0008","offers":{"price":"49.95","priceCurrency":"USD","availability":"OutOfStock","url":"https://shop.test/product?variant=8"}}
]}</script>"""


async def test_variant_picker_cross_checks_sku_and_both_links():
    res = await read(GROUP + PICKER, want=["sku", "price", "availability"])
    assert res["preview"]["records"] == [{"sku": "0007", "price": "24.95", "availability": "InStock"}]
    assert (await read_result(res["run_id"], replay=True))["status"] == "unchanged"


@pytest.mark.parametrize(
    ("html", "path"),
    [
        (GROUP + PICKER.replace("0007", "0008"), "/product"),
        (GROUP.replace("https://shop.test", "https://other.test") + PICKER, "/product"),
        (GROUP.replace("variant=7#", "variant=5#") + PICKER, "/product"),
        (GROUP + PICKER + PICKER.replace("7", "8"), "/product"),
        (GROUP + PICKER, "/product?variant=8"),
        (GROUP + "<aside>" + PICKER + "</aside>", "/product"),
        (GROUP + PICKER.replace('{"id":7', "{invalid"), "/product"),
    ],
)
async def test_mismatched_or_ambiguous_picker_does_not_select_sku(html, path):
    r = await read(html, original=path, want=["sku", "price", "availability"])
    assert all(not row.get("sku") for row in r["preview"].get("records", []))
