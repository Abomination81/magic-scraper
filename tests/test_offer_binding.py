"""An identifier is meaningful only in its own catalog or seller context."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from magic_scraper import keychain, keychain_results as store
from magic_scraper.cli import main
from magic_scraper.offer_review import OfferReference
from magic_scraper.page_batch import merge
from test_gtin_review import markup, read as read_barcode
from test_offer_context import offer
from test_product_release import read
from test_selected_offers import EXTRA, HIDDEN_PANEL, ITEM, OTHER_PICKER, PANEL, group, multi


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "ROOT", tmp_path / "saved")


def reference(result, **changes):
    return OfferReference(
        **(
            dict(
                run_id=result["run_id"],
                snapshot_sha256=result["replay"]["snapshot_sha256"],
                source="merchant_feed",
                judgment="same",
                sku="0009-A",
                price="89.9",
                currency="EUR",
                availability="OutOfStock",
            )
            | changes
        )
    )


async def test_seller_match_cannot_override_a_conflicting_trade_item():
    result = await read_barcode(markup())
    for code, expected in [("04006381333931", "match"), ("5901234123457", "mismatch")]:
        ref = reference(result, gtin=code)
        checked = await keychain.read_result(ref.run_id, product_reference=ref)
        assert checked["status"] == checked["fields"]["gtin"] == expected
        assert checked["fields"]["price"] == ("match" if expected == "match" else "unknown")
        assert checked["offer_scope"] == {"identifier": "page_code", "price": "sale"}
        assert code not in json.dumps(checked)
    assert (await keychain.read_result(ref.run_id, replay=True))["status"] == "unchanged"
    for wrong in (" 4006381333931", "4006381333932", "123456", 4006381333931):
        with pytest.raises(ValidationError):
            reference(result, gtin=wrong)


async def test_asin_never_authorizes_a_seller_price():
    item = """<html><head><link rel="canonical" href="/dp/M123456789">
    <meta property="product:price:amount" content="89.90">
    <meta property="product:price:currency" content="EUR">
    <meta property="product:availability" content="OutOfStock"></head><body>
    <div id="title_feature_div" data-csa-c-asin="M123456789"><h1><span id="productTitle">Lamp</span></h1></div>
    <div id="buybox"><form id="addToCart"><input type="hidden" name="ASIN" value="M123456789"></form></div>
    </body></html>"""
    result = await read(item, original="/dp/M123456789", want=["sku", "price", "availability"])
    rid = result["run_id"]
    assert result["sniper"]["offer_scope"]["identifier"] == "catalog_asin"
    seller = await keychain.read_result(rid, product_reference=reference(result, sku="M123456789"))
    assert seller["status"] == "unknown" and set(seller["fields"].values()) == {"unknown"}
    for code, expected in [("M123456789", "match"), ("N123456789", "mismatch")]:
        ref = reference(result, source="reviewer", sku=None, asin=code)
        catalog = await keychain.read_result(rid, product_reference=ref)
        assert catalog["fields"]["asin"] == expected
        assert catalog["status"] == expected
    assert (await keychain.read_result(rid, replay=True))["status"] == "unchanged"


async def test_batch_review_by_binding_not_order(monkeypatch, tmp_path, capsys):
    one = await read_barcode(markup())
    two = await read_barcode(markup().replace("0009-A", "OTHER"))
    refs = [reference(two, sku="OTHER"), reference(one)]
    for i, res in enumerate((one, two)):
        res["url"] = f"https://shop.test/{i}"
    batch = merge([one, two], {}, ["sku", "price", "availability"])
    rid = batch["run_id"]
    monkeypatch.setattr("httpx.AsyncClient.send", AsyncMock(side_effect=AssertionError("network")))
    complete = await keychain.read_result(rid, product_references=refs)
    assert complete["status"] == "match" and complete["counts"] == {"match": 2}
    assert [row["run_id"] for row in complete["sources"]] == [one["run_id"], two["run_id"]]
    assert (await keychain.read_result(rid, replay=True))["status"] == "unchanged"
    short = await keychain.read_result(rid, product_references=refs[:1])
    assert short["status"] == "partial" and short["counts"]["unreviewed"] == 1
    mismatch = await keychain.read_result(rid, product_references=[reference(two)])
    assert mismatch["status"] == "mismatch"
    for bad in (
        [],
        [refs[0], refs[0]],
        [reference(one, run_id="a" * 32)],
        [reference(one, snapshot_sha256="0" * 64)],
    ):
        with pytest.raises(ValueError):
            await keychain.read_result(rid, product_references=bad)
    with pytest.raises(ValueError):
        await keychain.read_result(rid, replay=True, product_references=refs)
    file = tmp_path / "offers.json"
    file.write_text(json.dumps([r.model_dump() for r in refs]))
    monkeypatch.setattr("sys.argv", ["scraper", "read", rid, "--product-references", str(file)])
    with pytest.raises(SystemExit) as flag:
        await asyncio.to_thread(main)
    assert flag.value.code == 0 and json.loads(capsys.readouterr().out) == complete
    (store.run_path(refs[0].run_id) / "replay.json").write_text("{}")
    with pytest.raises(ValueError, match="snapshot"):
        await keychain.read_result(rid, product_references=refs)


async def test_batch_diagnosis_retains_failures_and_omissions():
    one = await read_barcode(markup())
    one["url"] = "https://shop.test/a"
    blocked = dict(
        status="failed",
        stop="robots_unavailable",
        url="https://other.test/b",
        acquisition_failure={
            "diagnosis": dict(problem="rules_forbidden", responsibility="external", verification=False)
        },
    )
    batch = merge([one, blocked], {}, ["price", "sku"])
    assert batch["acquisition_issues"]["problems"] == {"rules_forbidden": 1}
    sources = await keychain.read_result(batch["run_id"], section="sources")
    assert sources["rows"][0]["offer_scope"] == one["sniper"]["offer_scope"]
    check = await keychain.read_result(batch["run_id"], product_references=[reference(one)])
    assert check["counts"] == {"match": 1, "unavailable": 1} and check["status"] == "partial"


def product(sku, offers):
    obj = {"@type": "Product", "sku": sku, "name": "Lamp", "offers": offers}
    return f'<script type="application/ld+json">{json.dumps(obj)}</script>'


BASE = {"price": "89.90", "priceCurrency": "EUR", "availability": "OutOfStock"}


@pytest.mark.parametrize(
    "offers",
    [
        [BASE | {"availability": "InStock"}, BASE],
        [BASE, BASE],
        {
            "@type": "AggregateOffer",
            "priceCurrency": "EUR",
            "lowPrice": 89.90,
            "highPrice": 89.90,
            "offerCount": 2,
        },
        {
            "@type": "AggregateOffer",
            "priceCurrency": "EUR",
            "lowPrice": 89.90,
            "highPrice": 99.90,
            "offerCount": 2,
        },
    ],
)
async def test_unspecified_seller_cannot_confirm_a_merchant_offer(offers):
    res = await read(product("0009-A", offers), want=["sku", "price", "availability"])
    ref = reference(res)
    check = await keychain.read_result(res["run_id"], product_reference=ref)
    assert check["comparison_limit"] == "offer_not_selected"
    assert (
        check["status"] == "unknown"
        and check["fields"]["price"] == check["fields"]["availability"] == "unknown"
    )
    assert check["offer_scope"] == res["sniper"]["offer_scope"]
    batch = merge([dict(res, url="https://shop.test/p")], {}, ["sku", "price"])
    assert (await keychain.read_result(batch["run_id"], product_references=[ref]))["status"] == "partial"


@pytest.mark.parametrize("query", ["", "?sku=0009-A", "?productid=0009-A"])
async def test_redundant_url_keeps_explicit_structured_sku(query):
    result = await read(product("0009-A", BASE), original="/p" + query, want=["sku", "price", "availability"])
    check = await keychain.read_result(result["run_id"], product_reference=reference(result))
    assert check["status"] == "match"
    assert check["offer_scope"] == result["sniper"]["offer_scope"]


@pytest.mark.parametrize("duplicate", ["", '<span class="sku">M123456789</span>'])
async def test_asin_repeated_in_generic_sku_does_not_become_a_seller_code(duplicate):
    result = await read(
        product("M123456789", BASE) + "<p>ASIN: M123456789</p>" + duplicate,
        original="/dp/M123456789",
        want=["sku", "price", "availability"],
    )
    check = await keychain.read_result(
        result["run_id"], product_reference=reference(result, sku="M123456789")
    )
    assert check["offer_scope"] == result["sniper"]["offer_scope"]
    assert check["status"] == "unknown" and check["fields"]["price"] == "unknown"
    check = await keychain.read_result(
        result["run_id"], product_reference=reference(result, sku=None, source="reviewer", asin="M123456789")
    )
    assert check["status"] == "match"


def test_listing_number_cannot_authorize_seller_match():
    from magic_scraper.offer_scope import offer_scope

    value = "123456789012"
    assert (
        offer_scope({"sku": "visible"}, {"sku": value}, "https://www.ebay.com/itm/" + value)["identifier"]
        == "listing_id"
    )


@pytest.mark.parametrize("mode", ["nested", "aggregate", "unrelated"])
async def test_offer_ownership_follows_the_active_product(mode):
    lamp = {
        "@type": "Product",
        "name": "Lamp",
        "sku": "0009-A",
        "offers": [BASE, BASE | {"availability": "InStock"}],
    }
    if mode == "nested":
        obj = {"@type": "WebPage", "mainEntity": lamp}
    elif mode == "aggregate":
        agg = {
            "@type": "AggregateOffer",
            "lowPrice": 89.90,
            "highPrice": 89.90,
            "priceCurrency": "EUR",
            "offerCount": 2,
        }
        obj = {
            "@type": "ProductGroup",
            "hasVariant": [
                lamp | {"url": "/product", "offers": agg},
                lamp | {"url": "/other", "sku": "other"},
            ],
        }
    else:
        obj = [lamp | {"offers": BASE}, {"@type": "Event", "offers": [BASE, BASE]}]
    result = await read(
        '<script type="application/ld+json">' + json.dumps(obj) + "</script>",
        want=["sku", "availability", "price"],
    )
    check = await keychain.read_result(result["run_id"], product_reference=reference(result))
    if mode == "unrelated":
        assert check["status"] == "match"
    else:
        assert check["comparison_limit"] == "offer_not_selected" and check["status"] == "unknown"


async def test_linked_offer_is_not_a_selected_merchant():
    html = """<main data-sku="A7"><h1>Lamp</h1><meta itemprop="priceCurrency" content="EUR">
        <a href="/gp/offer-listing/A7/">New (4) from <span class="price">€9</span></a></main>"""
    result = await read(html, want=["sku", "price", "availability"])
    ref = reference(result, sku="A7", price="9", availability="InStock")
    check = await keychain.read_result(ref.run_id, product_reference=ref)
    assert check["fields"]["price"] == "unknown" and check["comparison_limit"] == "offer_not_selected"


async def test_related_item_never_confirms_an_asin():
    html = product("", BASE) + "<aside class='related'><span class='sku'>M123456789</span></aside>"
    result = await read(html, original="/dp/M123456789", want=["sku", "price", "availability"])
    ref = reference(result, sku=None, asin="M123456789", source="reviewer")
    check = await keychain.read_result(ref.run_id, product_reference=ref)
    assert check["fields"]["asin"] == "unknown"


@pytest.mark.parametrize("query", ["?variant=22", "?Variant=22", "?variant=22&variant=11"])
async def test_explicit_variant_never_falls_back_to_a_flat_sibling_path(query):
    lamp = multi()
    lamp["offers"][1]["url"] = "/other?variant=22"
    result = await read(
        product(lamp["sku"], lamp["offers"]) + PANEL,
        original="/lamp" + query,
        want=["sku", "price", "availability"],
    )
    rid = result["run_id"]
    details = (await keychain.read_result(rid, "product_details"))["rows"]
    assert details == [{"name": "Lamp", "sku": "L-2"}]
    ref = reference(result, sku="L-1", price="6", currency="GBP", availability="InStock")
    check = await keychain.read_result(rid, product_reference=ref)
    assert check["fields"]["price"] == check["fields"]["availability"] == "unknown"


async def test_explicit_variant_with_matching_panel_keeps_the_selected_offer():
    lamp = multi()
    result = await read(
        product(lamp["sku"], lamp["offers"]) + PANEL,
        original="/lamp?variant=22",
        want=["sku", "price", "availability"],
    )
    ref = reference(result, sku="L-2", price="12", currency="GBP")
    check = await keychain.read_result(ref.run_id, product_reference=ref)
    assert check["status"] == "match"
    assert check["offer_scope"]["price"] == "listed"


@pytest.mark.parametrize(
    "parent",
    [
        {"@type": "AggregateOffer", "lowPrice": 9, "highPrice": 9, "offerCount": 2},
        {"@type": "https://schema.org/AggregateOffer"},
        {"lowprice": 9, "highprice": 9},
    ],
)
async def test_one_sample_cannot_select_a_merchant_from_an_aggregate(parent):
    sample = {"@type": "Offer", "priceCurrency": "USD", "price": 9, "availability": "InStock"}
    offers = parent | {"priceCurrency": "USD", "offers": [sample]}
    result = await read(product("A7", offers), want=["sku", "price", "availability"])
    ref = reference(result, sku="A7", price="9", currency="USD", availability="InStock")
    check = await keychain.read_result(ref.run_id, product_reference=ref)
    assert result["sniper"]["offer_scope"]["price"] == "multiple_offers"
    assert check["status"] == "unknown"
    assert check["comparison_limit"] == "offer_not_selected"
    assert check["fields"] == {"sku": "match", "price": "unknown", "availability": "unknown"}


@pytest.mark.parametrize("heading", ["<h1>Lamp</h1>", '<h2 itemprop="name">Lamp</h2>'])
@pytest.mark.parametrize("label", ['<span class="sku" itemprop="sku">A7</span>', "<p>SKU: A7</p>"])
@pytest.mark.parametrize("nested", [False, True])
async def test_heading_selected_root_cannot_borrow_another_product_sku(heading, label, nested):
    root = ITEM.replace(
        '<div itemprop="offers">',
        heading + '<div itemprop="offers"><meta itemprop="priceCurrency" content="USD">',
    )
    sibling = EXTRA.replace('<meta itemprop="sku" content="OTHER">', label)
    html = root.removesuffix("</div>") + sibling + "</div>" if nested else root + sibling
    result = await read(html, want=["sku", "price", "availability"])
    assert result["preview"]["records"] == [{"price": "99", "availability": "InStock"}]
    ref = reference(result, sku="A7", price="99", currency="USD", availability="InStock")
    check = await keychain.read_result(ref.run_id, product_reference=ref)
    assert check["fields"] == {"sku": "missing", "price": "unknown", "availability": "unknown"}


@pytest.mark.parametrize(
    "container,expected",
    [
        ("<aside class='related'>{}</aside>", "unknown"),
        ("<section id='recommendations'>{}</section>", "unknown"),
        ("<section itemprop='isRelatedTo'>{}</section>", "unknown"),
        ("<main>{}</main>", "match"),
    ],
)
async def test_only_primary_microdata_can_confirm_an_asin(container, expected):
    html = product("", BASE) + container.format('<span itemprop="sku">M123456789</span>')
    result = await read(html, original="/dp/M123456789", want=["sku", "price", "availability"])
    ref = reference(result, sku=None, asin="M123456789", source="reviewer")
    check = await keychain.read_result(ref.run_id, product_reference=ref)
    assert check["offer_scope"]["identifier"] == "catalog_asin"
    assert check["fields"]["asin"] == check["status"] == expected


@pytest.mark.parametrize("markup", ["", HIDDEN_PANEL])
@pytest.mark.parametrize("reverse", [False, True])
def test_unselected_stock_must_belong_to_the_product_sku(markup, reverse):
    lamp = multi()
    if reverse:
        lamp["offers"].reverse()
    row, report, _ = offer(lamp, markup, "https://shop.test/lamp")
    assert row["sku"] == "L-2" and "price" not in row
    assert row.get("availability") in (None, "OutOfStock")
    assert report["offer_scope"]["price"] == "multiple_offers"


@pytest.mark.parametrize("other", ["InStock", "", "PreOrder"])
def test_unidentified_variants_require_stock_consensus(other):
    lamp = multi()
    for choice in lamp["offers"]:
        del choice["sku"]
    lamp["offers"][0]["availability"] = other
    row, _, _ = offer(lamp, url="https://shop.test/lamp")
    assert row == {"sku": "L-2"}
    lamp["offers"][0]["availability"] = "OutOfStock"
    row, _, _ = offer(lamp, url="https://shop.test/lamp")
    assert row == {"sku": "L-2", "availability": "OutOfStock"}


@pytest.mark.parametrize(
    "label",
    [
        '<div class="current-price">£6</div>',
        '<div class="current-price"><span hidden>£6</span></div>',
        '<span class="offer-price">£6</span>',
        '<span class="sale-price">£6</span>',
        '<span class="product-price">£6</span>',
        '<span data-sale-price="6"></span>',
    ],
)
async def test_generic_amount_cannot_authorize_a_sibling_offer(label):
    lamp = multi()
    result = await read(
        product(lamp["sku"], lamp["offers"]) + label,
        original="/lamp",
        want=["sku", "price", "availability"],
    )
    (row,) = result["preview"]["records"]
    assert row["sku"] == "L-2" and "price" not in row
    assert row.get("availability") in (None, "OutOfStock")
    ref = reference(result, sku="L-2", price="6", currency="GBP", availability="InStock")
    review = await keychain.read_result(ref.run_id, product_reference=ref)
    assert review["fields"] == {"sku": "match", "price": "unknown", "availability": "unknown"}
    assert review["status"] == "unknown"
    assert (await keychain.read_result(ref.run_id, replay=True))["status"] == "unchanged"


@pytest.mark.parametrize(
    "sku,address,path,markup",
    [
        ("L-1", "/lamp?variant=11", "/lamp?variant=22", PANEL),
        ("L-1", "/lamp", "/lamp", ""),
        ("L-1", "/lamp?variant=22", "/lamp", PANEL),
        ("L-2", "/lamp?variant=11", "/lamp?variant=22", ""),
        ("L-2", "/lamp?variant=11", "/lamp", PANEL),
        ("L-2", "/lamp", "/lamp", PANEL),
        ("L-2", "/other?variant=22", "/lamp?variant=22", ""),
        ("L-2", "/lamp?variant=22&variant=11", "/lamp?variant=22", ""),
        ("L-2", "/lamp?variant=22", "/lamp?Variant=11", ""),
        ("L-2", "/lamp?variant=22", "/lamp", HIDDEN_PANEL),
    ],
)
async def test_single_offer_cannot_bypass_ownership(sku, address, path, markup):
    choice = multi()["offers"][0] | {"sku": sku, "url": address}
    result = await read(
        product("L-2", choice) + markup,
        original=path,
        want=["sku", "price", "availability"],
    )
    assert result["preview"]["records"] == [{"sku": "L-2"}]
    ref = reference(result, sku="L-2", price="6", currency="GBP", availability="InStock")
    review = await keychain.read_result(ref.run_id, product_reference=ref)
    assert review["status"] == "unknown"
    assert review["fields"]["price"] == review["fields"]["availability"] == "unknown"


@pytest.mark.parametrize("query", ["", "?variant=22"])
@pytest.mark.parametrize("panel", ["", PANEL])
async def test_consistent_single_variant_keeps_its_own_fields(query, panel):
    choice = multi()["offers"][1]
    result = await read(
        product("L-2", choice) + panel, original="/lamp" + query, want=["sku", "price", "availability"]
    )
    assert result["preview"]["records"] == [{"sku": "L-2", "price": "12", "availability": "OutOfStock"}]
    ref = reference(result, sku="L-2", price="12", currency="GBP")
    assert (await keychain.read_result(ref.run_id, product_reference=ref))["status"] == "match"


@pytest.mark.parametrize("suffix", ["", "?variant=11"])
@pytest.mark.parametrize("panel", [PANEL, HIDDEN_PANEL, PANEL + PANEL])
def test_path_cannot_override_a_rejected_selection(suffix, panel):
    lamp = multi()
    lamp["offers"][0]["url"] = "/lamp" + suffix
    lamp["offers"][1]["url"] = "/other?variant=22"
    row, report, _ = offer(lamp, panel, "https://shop.test/lamp")
    assert row == {"sku": "L-2"}
    assert report["offer_scope"]["price"] == "multiple_offers"
    del lamp["sku"]
    assert not offer(lamp, panel, "https://shop.test/lamp")[0]


def test_product_group_path_cannot_override_selected_panel():
    data = group()
    data["hasVariant"][0]["url"] = "/jacket"
    data["hasVariant"][1]["url"] = "/other"
    row, _, _ = offer(data, PANEL, "https://shop.test/jacket")
    assert not row


COLLECTION = "/collections/sale/products/lamp"
CANONICAL = '<link rel="canonical" href="https://shop.test/products/lamp">'


@pytest.mark.parametrize("query", ["", "?variant=22"])
@pytest.mark.parametrize("picked", [False, True])
async def test_collection_uses_exact_canonical_product_for_offer(query, picked):
    lamp = multi()
    for choice in lamp["offers"]:
        choice["url"] = "/products" + choice["url"]
    if picked:
        data = {
            "@type": "ProductGroup",
            "hasVariant": [
                {"@type": "Product", "sku": choice["sku"], "@id": key, "offers": choice}
                for key, choice in zip(("11", "22"), lamp["offers"], strict=True)
            ],
        }
        picker = '<script type="application/json" data-selected-variant>{"id":22,"sku":"L-2"}</script>'
    else:
        data = lamp | {"offers": lamp["offers"][1]}
        del data["offers"]["sku"]
        picker = ""
    html = f'<head>{CANONICAL}<script type="application/ld+json">{json.dumps(data)}</script></head>'
    result = await read(
        html + f"<main>{picker}</main>", original=COLLECTION + query, want=["sku", "price", "availability"]
    )
    assert result["preview"]["records"] == [{"sku": "L-2", "price": "12", "availability": "OutOfStock"}]
    assert result["sniper"]["offer_scope"]["price"] == "listed"


@pytest.mark.parametrize(
    "url,canonical,address",
    [
        (COLLECTION, "", "/products/lamp?variant=22"),
        (COLLECTION, CANONICAL * 2, "/products/lamp?variant=22"),
        (
            COLLECTION,
            CANONICAL.replace("shop.test", "other.test"),
            "https://other.test/products/lamp?variant=22",
        ),
        (COLLECTION, CANONICAL.replace("lamp", "bulb"), "/products/bulb?variant=22"),
        (COLLECTION, CANONICAL, "/products/bulb?variant=22"),
        (COLLECTION, CANONICAL, "//other.test/products/lamp?variant=22"),
        (COLLECTION, CANONICAL.replace("lamp", "lamp?variant=11"), "/products/lamp?variant=22"),
        (COLLECTION + "?variant=11", CANONICAL, "/products/lamp?variant=22"),
        (COLLECTION.replace("collections", "accessories"), CANONICAL, "/products/lamp?variant=22"),
    ],
)
async def test_collection_cannot_substitute_a_different_offer(url, canonical, address):
    lamp = multi()
    lamp["offers"] = lamp["offers"][1] | {"url": address}
    html = f"<head>{canonical}{product(lamp['sku'], lamp['offers'])}</head><main></main>"
    result = await read(html, original=url, want=["sku", "price", "availability"])
    assert result["preview"]["records"] == [{"sku": "L-2"}]
    assert result["sniper"]["offer_scope"]["price"] == "multiple_offers"


@pytest.mark.parametrize("owner", [None, "L-2"])
@pytest.mark.parametrize("suffix", ["?variant=11", "/red"])
def test_generic_price_does_not_select_one_of_two_variants_with_no_distinct_sku(owner, suffix):
    lamp = multi()
    for choice in lamp["offers"]:
        choice["sku"] = owner
    lamp["offers"][0]["url"] = "/lamp" + suffix
    if suffix == "/red":
        lamp["offers"][1]["url"] = "/lamp/blue"
    row, report, _ = offer(lamp, '<div class="current-price">£6</div>', "https://shop.test/lamp")
    assert row == {"sku": "L-2"}
    assert report["offer_scope"]["price"] == "multiple_offers"


def test_generic_price_can_confirm_the_unique_matching_sku():
    row, report, _ = offer(multi(), '<div class="current-price">£12</div>', "https://shop.test/lamp")
    assert row == {"sku": "L-2", "price": "12", "availability": "OutOfStock"}
    assert report["offer_scope"]["price"] == "listed"


@pytest.mark.parametrize("markup", ["", PANEL, '<product-price selected="22"><div>£12</div></product-price>'])
def test_path_alone_cannot_replace_product_sku(markup):
    lamp = multi()
    lamp["offers"][0]["url"] = "/lamp"
    lamp["offers"][1]["url"] = "/other"
    row, report, _ = offer(lamp, markup, "https://shop.test/lamp")
    assert row == {"sku": "L-2"}
    assert report["offer_scope"]["price"] == "multiple_offers"


def test_one_element_list_does_not_establish_variant_ownership():
    lamp = multi()
    lamp["offers"] = lamp["offers"][:1]
    row, report, _ = offer(lamp, PANEL, "https://shop.test/lamp?variant=22")
    assert row == {"sku": "L-2"}
    assert report["offer_scope"]["price"] == "multiple_offers"


@pytest.mark.parametrize(
    "want",
    [
        ["availability"],
        ["sku", "availability"],
        ["price_currency"],
        ["/availability"],
        ["Availability"],
        ["AVAILABILITY"],
        ["Price_Currency"],
        ["priceCurrency"],
        ["currency"],
        ["pricecurrency"],
    ],
)
async def test_rejected_offer_cannot_return_via_raw_projection(want):
    item = product("L-2", multi()["offers"][0])
    result = await read(item, original="/lamp?variant=22", want=want)
    rows = result.get("preview", {}).get("records", [])
    assert rows == ([{"sku": "L-2"}] if "sku" in want else [])
    assert (await keychain.read_result(result["run_id"], replay=True))["status"] == "unchanged"


@pytest.mark.parametrize("url", ["/lamp", ""])
async def test_visible_picker_disagreement_without_query_or_panel(url):
    offer = multi()["offers"][1] | {"url": url}
    result = await read(
        product("L-2", offer) + OTHER_PICKER, original="/lamp", want=["sku", "availability", "price"]
    )
    assert not result.get("preview", {}).get("records")
    ref = reference(result, sku="L-2", price="12", currency="GBP", availability="OutOfStock")
    report = await keychain.read_result(ref.run_id, product_reference=ref)
    assert report["status"] == "unknown" and report["fields"]["sku"] == "unknown"
    assert (await keychain.read_result(ref.run_id, replay=True))["status"] == "unchanged"


@pytest.mark.parametrize("redirect", [False, True])
@pytest.mark.parametrize(
    "fields", [["sku", "price", "availability"], ["SKU", "Price", "Availability"], ["priceCurrency"]]
)
async def test_picker_disagreement_on_arrival_holds_automatic_offer(redirect, fields):
    target = "/lamp?variant=22"
    item = product("L-2", {"price": "12", "priceCurrency": "GBP", "availability": "OutOfStock"})
    result = await read(
        item + OTHER_PICKER,
        original="/lamp" if redirect else target,
        final=target if redirect else "",
        want=fields,
    )
    assert not result.get("preview", {}).get("records")
    assert result["product_hold"]["reason"] == "different_item"
    ref = reference(result, sku="L-2", price="12", currency="GBP", availability="OutOfStock")
    assert (await keychain.read_result(ref.run_id, product_reference=ref))["status"] != "match"
    assert (await keychain.read_result(ref.run_id, replay=True))["status"] == "unchanged"


@pytest.mark.parametrize("marker", ['data-offer-sku="L-1"', 'data-variant-id="11"', "hidden"])
async def test_displayed_item_marker_must_own_the_price_text(marker):
    data = multi()
    markup = f"""<main><div data-cnstrc-product-detail="true" data-cnstrc-item-id="L-2"
            data-cnstrc-item-price="12"><span data-cnstrc-item-price="12">
            <b {marker}>£12</b></span></div></main>"""
    result = await read(
        product("L-2", data["offers"]) + markup, original="/lamp", want=["sku", "price", "availability"]
    )
    assert all("price" not in row for row in result.get("preview", {}).get("records", []))
