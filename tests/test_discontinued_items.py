"""A product code and an offer SKU are distinct only with explicit variant evidence."""

import json

import pytest

from magic_scraper.page_extract import extract_page, selectors
from magic_scraper.product_review import _identity_issue


URL = "https://shop.test/lamp"
STOCK_BUTTON = '<button type="button" id="store-stock-button"><span>Check in-store stock</span></button>'
IDENTIFIERS = 'productname="{title}" skuid="00124" productcode="0123"'
RENDERED = (
    f'<div aria-busy="false"><jl-store-stock {IDENTIFIERS} isdisabled="false" isloading="false" '
    f'buttontext="Check in-store stock"><div>{STOCK_BUTTON}</div></jl-store-stock></div>'
)
STATIC = (
    f'<div aria-busy="true"><jl-store-stock {IDENTIFIERS} isdisabled="false" isloading="true" '
    'buttontext="Loading..."></jl-store-stock></div>'
)


def extract(*, title="Lamp", status="Discontinued", sizes=False, control=RENDERED, change=None):
    offer = {"@type": "Offer", "sku": "00124", "url": URL, "availability": status}
    variant = {
        "title": title,
        "canonicalURL": "/lamp",
        "aliases": {"skuId": "00124"},
        "displayCode": "0123",
    }
    variants = [variant]
    product = {"@type": "Product", "name": "Lamp", "url": URL, "offers": offer}
    if sizes:
        variants.append(dict(variant, title="Lamp, L", aliases={"skuId": "00125"}, displayCode="0124"))
        product["offers"] = [offer, dict(offer, sku="00125")]
    state = {"props": {"pageProps": {"product": {"variants": variants}}}}
    markup = f"""
        <link rel="canonical" href="{URL}">
        <script type="application/ld+json">{json.dumps(product)}</script>
        <script id="__NEXT_DATA__" type="application/json">{json.dumps(state)}</script>
        <main><h1>Lamp</h1>
          {control.format(title=title)}
          <strong>Product code: <!-- -->0123</strong>
        </main>"""
    if change:
        assert change[0] in markup
        markup = markup.replace(*change)
    page = extract_page(markup, URL, {"content-type": "text/html"}, selectors("", {}, ""))
    return page.sections["product_details"][0], page.sections["product_evidence"][0]


@pytest.mark.parametrize(
    "control",
    [STATIC, RENDERED, f'<div style="opacity:0.5">{RENDERED}</div>'],
    ids=["static", "rendered", "partially-visible"],
)
def test_discontinued_offer_keeps_display_code_separate(control):
    item, facts = extract(control=control)
    assert item == {"name": "Lamp", "sku": "00124", "availability": "Discontinued"}
    assert facts["sku"] == "json_ld"
    assert facts["observations"]["product_code"]["visible"] == "0123"
    assert facts["observations"]["sku"] == {
        "json_ld": "00124",
        "stock_control": "00124",
        "variant_state": "00124",
    }
    assert not _identity_issue(URL, URL, facts, item, check_picker=True)


@pytest.mark.parametrize(
    "options",
    [
        {"title": "Lamp, Charcoal"},
        {"status": "InStock"},
        {"change": ('skuid="00124"', 'skuid="124"')},
        {"change": ('productcode="0123"', 'productcode="123"')},
        {"change": ('"skuId": "00124"', '"skuId": "124"')},
        {"change": ('"displayCode": "0123"', '"displayCode": "123"')},
        {"change": ('"canonicalURL": "/lamp"', '"canonicalURL": "/other"')},
        {"change": ('id="__NEXT_DATA__"', 'id="other"')},
        {"control": f'<input type="hidden" {IDENTIFIERS}>'},
        {"change": ("jl-store-stock", "div")},
        {"change": ("jl-store-stock", "stock-check")},
        {"change": ("<jl-store-stock ", "<jl-store-stock hidden ")},
        {"change": ("<jl-store-stock ", "<jl-store-stock inert ")},
        {"change": ("<jl-store-stock ", '<jl-store-stock class="related" ')},
        {"change": ("<jl-store-stock ", '<jl-store-stock type="hidden" ')},
        {"change": ('isdisabled="false"', 'isdisabled="true"')},
        {"control": f"<div inert>{STATIC}</div>"},
        {"control": f"<dialog>{RENDERED}</dialog>"},
        {"control": f"<div popover>{RENDERED}</div>"},
        {"control": f'<div popover="manual">{STATIC}</div>'},
        {"control": f'<div style="display:none">{STATIC}</div>'},
        {"control": f'<div style="content-visibility:hidden">{STATIC}</div>'},
        {"control": f'<div style="opacity:0">{RENDERED}</div>'},
        {"control": f'<div style="opacity:.0">{RENDERED}</div>'},
        {"control": f'<div style="color:red; OPACITY: +00.00% !important">{STATIC}</div>'},
        {"control": f'<div style="opacity:-0e2">{RENDERED}</div>'},
        {"control": f'<div style="opacity:1e-50">{RENDERED}</div>'},
        {"control": f'<div style="opacity:1e-45%">{RENDERED}</div>'},
        {"control": f'<div style="opacity:0.00000001%">{RENDERED}</div>'},
        {"control": rf'<div style="op\61 city:0">{RENDERED}</div>'},
        {"control": f'<div style="opacity:-1">{RENDERED}</div>'},
        {"control": f'<div style="opacity:calc(0)">{RENDERED}</div>'},
        {"control": f'<div style="opacity:0/* hidden */">{RENDERED}</div>'},
        {"control": f'<div style="opacity:var(--faint)">{RENDERED}</div>'},
        {"control": f'<div class="sr-only">{STATIC}</div>'},
        {"change": ("<button ", "<button hidden ")},
        {"change": ("<button ", '<button aria-disabled="true" ')},
        {"change": ("<button ", "<button disabled ")},
        {"change": (STOCK_BUTTON, "")},
        {"change": ("</main>", '<input type="hidden" skuid="00125"></main>')},
        {"change": ("Product code:", "SKU:")},
        {"change": ("<h1>Lamp", "<h1>Another lamp")},
        {"change": ('"@type": "Offer"', '"@type": "Offer", "price": "12"')},
    ],
)
def test_unproven_pair_keeps_identifier_hold(options):
    item, facts = extract(**options)
    assert _identity_issue(URL, URL, facts, item, check_picker=True) == "ambiguous_identifier"
    assert facts["observations"]["sku"] == {"json_ld": "00124", "visible": "0123"}


def test_default_size_code_is_not_an_offer_selection():
    item, facts = extract(title="Lamp, S", sizes=True)
    assert item == {"name": "Lamp", "availability": "Discontinued"}
    assert facts["unselected_offers"]
    assert facts["observations"]["product_code"]["visible"] == "0123"
    assert "sku" not in facts["observations"]
