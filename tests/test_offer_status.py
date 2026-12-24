"""Sold-out controls must describe the selected product, not another option."""

import json

import pytest

from magic_scraper.page_extract import extract_page, selectors


PANEL = """<section class="product-purchase">
    <h3>Concert pass</h3>
    <div class="purchase-btn"><a role="button" class="btn disabled" href="#">搶購一空</a></div>
</section>"""


def extract_status(panel=PANEL, *, status="InStock", path="/p?pid=S-42", sku="S-42", until="2001-01-01"):
    item = {
        "@type": "Product",
        "name": "Concert pass",
        "sku": sku,
        "offers": {"price": "25", "availability": status, "priceValidUntil": until},
    }
    markup = f"""<script type="application/ld+json">{json.dumps(item)}</script>
        <main><h1>Concert pass</h1>{panel}</main>"""
    page = extract_page(
        markup, "https://shop.test" + path, {"content-type": "text/html"}, selectors("", {}, "")
    )
    return page.sections["product_details"][0], page.sections["product_evidence"][0]


def test_sold_out_control_overrides_structured_stock_and_preserves_conflict():
    row, facts = extract_status()
    assert row["availability"] == "OutOfStock"
    assert (row["price"], row["sku"]) == ("25", "S-42")
    assert facts["sku"] == "page_url"
    assert facts["observations"]["sku"] == {"page_url": "S-42", "json_ld": "S-42"}
    assert facts["availability"] == "visible"
    assert facts["basis"]["availability"] == "explicit_unavailable"
    assert facts["conflicts"] == ["availability"]
    assert facts["observations"]["availability"] == {"json_ld": "InStock", "visible": "OutOfStock"}


def test_native_disabled_control_and_matching_visible_sku():
    panel = (
        '<div class="buy-box" data-sku="S-42"><h2>Concert pass</h2><button disabled>Sold out</button></div>'
    )
    assert extract_status(panel, path="/shop", until="2099-01-01")[0]["availability"] == "OutOfStock"


@pytest.mark.parametrize(
    "panel",
    [
        "",
        "<p>搶購一空</p>",
        PANEL.replace("Concert pass", "Other pass"),
        PANEL.replace(" disabled", ""),
        PANEL.replace("搶購一空", "Previously sold out"),
        PANEL.replace("搶購一空", "<span hidden>搶購一空</span>"),
        PANEL.replace("搶購一空", '<span class="d-none">搶購一空</span>'),
        PANEL.replace("purchase-btn", "variant"),
        PANEL.replace("purchase-btn", 'purchase-btn" data-variant-id="red'),
        PANEL.replace("</section>", '<a href="/cart">Buy now</a></section>'),
        PANEL.replace("<section", '<section style="display:none"'),
        PANEL.replace("<section", '<section data-sku="other"'),
        PANEL.replace("</section>", "<button>Buy now</button></section>"),
        f'<div class="recommendations">{PANEL}</div>',
        f"<template>{PANEL}</template>",
        f"<h1>Other item</h1>{PANEL}",
        PANEL + PANEL,
    ],
)
def test_expiry_or_unrelated_status_does_not_override_stock(panel):
    row, facts = extract_status(panel)
    assert row["availability"] == "InStock"
    assert facts["availability"] == "json_ld"


@pytest.mark.parametrize("kwargs", [{"path": "/shop"}, {"sku": ""}, {"path": "/shop?pid=S-43"}])
def test_requires_agreeing_identifiers(kwargs):
    assert extract_status(**kwargs)[0]["availability"] == "InStock"


@pytest.mark.parametrize("status", ["PreOrder", "BackOrder", "OutOfStock"])
def test_other_structured_states_are_untouched(status):
    row, facts = extract_status(status=status)
    assert row["availability"] == status
    assert facts["availability"] == "json_ld"


@pytest.mark.parametrize("notice", ["Concert pass is sold out!", "【Concert pass】感謝參與，已全數賣光光。"])
def test_named_sold_out_and_disabled_purchase_keep_only_stock_and_code(notice):
    row, facts = extract_status(PANEL + f'<div class="sold-out"><h3>{notice}</h3></div>')
    assert row["sku"] == "S-42" and row["availability"] == "OutOfStock"
    assert "price" not in row and "conflicts" not in facts
    assert facts["price_excluded"] == "sold_out"
    assert facts["observations"]["superseded_availability"] == {"json_ld": "InStock"}
    assert facts["observations"]["superseded_price"]["json_ld"] == "25"


@pytest.mark.parametrize(
    "notice",
    [
        '<div class="sold-out"><h3>Child Concert pass is sold out!</h3></div>',
        '<div class="sold-out"><h3>Concert pass is sold out today only</h3></div>',
        '<div class="sold-out" hidden><h3>Concert pass sold out</h3></div>',
        '<div class="sold-out" data-offer-sku="X"><h3>Concert pass sold out</h3></div>',
        '<div class="sold-out variant"><h3>Concert pass sold out</h3></div>',
        '<aside class="soldout"><h3>Concert pass sold out</h3></aside>',
    ],
)
def test_unrelated_notice_leaves_conflict_for_review(notice):
    row, facts = extract_status(PANEL + notice)
    assert facts["conflicts"] == ["availability"]
    assert row["price"] == "25"


async def test_superseded_offer_stays_out_of_projected_records(tmp_path, monkeypatch):
    from magic_scraper import keychain, keychain_results
    from test_product_release import read

    monkeypatch.setattr(keychain_results, "ROOT", tmp_path)
    item = {
        "@type": "Product",
        "name": "Concert pass",
        "sku": "S-42",
        "offers": {"price": "25", "priceCurrency": "USD", "availability": "InStock"},
    }
    html = f"""<script type="application/ld+json">{json.dumps(item)}</script>
    <main><h1>Concert pass</h1>{PANEL}
    <div class="sold-out"><h3>Concert pass is sold out!</h3></div></main>"""
    result = await read(html, original="/events?pid=S-42", want=["sku", "availability", "price"])
    assert result["preview"]["records"] == [{"sku": "S-42", "availability": "OutOfStock"}]
    assert result["sniper"]["offer_context"]["price_excluded"] == "sold_out"
    assert (await keychain.read_result(result["run_id"], replay=True))["status"] == "unchanged"


@pytest.mark.parametrize("owner", ['data-variant-id="red"', 'data-offer-sku="OTHER"', 'data-asin="OTHER"'])
@pytest.mark.parametrize("location", ["section", "a", "container", "h3"])
def test_wrong_item_control_cannot_confirm_named_sellout(owner, location):
    if location == "container":
        panel = f"<div {owner}>{PANEL}</div>"
    else:
        panel = PANEL.replace(f"<{location}", f"<{location} {owner}")
    row, facts = extract_status(panel + '<div class="sold-out"><h3>Concert pass sold out!</h3></div>')
    assert row["price"] == "25" and row["availability"] == "InStock"
    assert "resolved_conflicts" not in facts


@pytest.mark.parametrize(
    "title",
    [
        'Concert pass <span data-variant-id="red">is sold out!</span>',
        '<span data-offer-sku="OTHER">Concert pass</span> is sold out!',
        'Concert pass <span class="variant">is sold out!</span>',
    ],
)
def test_nested_foreign_notice_cannot_end_sale(title):
    row, evidence = extract_status(PANEL + f'<div class="sold-out"><h3>{title}</h3></div>')
    assert row["price"] == "25" and evidence["conflicts"] == ["availability"]


@pytest.mark.parametrize(
    "panel",
    [PANEL.replace("product-purchase", "product-purchase variant"), f'<div class="variant">{PANEL}</div>'],
)
def test_variant_purchase_panel_cannot_end_sale(panel):
    row, evidence = extract_status(panel + '<div class="sold-out"><h3>Concert pass is sold out!</h3></div>')
    assert row["price"] == "25" and row["availability"] == "InStock"
    assert "resolved_conflicts" not in evidence


@pytest.mark.parametrize("cls", ["variant-option", "option", "size-swatch"])
def test_suboptions_never_confirm_a_whole_item_sellout(cls):
    heading = f'<div class="sold-out"><h3>Concert pass <span class="{cls}">is sold out!</span></h3></div>'
    row, facts = extract_status(PANEL + heading)
    assert facts["conflicts"] == ["availability"] and row["price"] == "25"
    row, facts = extract_status(PANEL.replace("purchase-btn", cls) + heading.replace(cls, "notice"))
    assert row["availability"] == "InStock" and row["price"] == "25"
