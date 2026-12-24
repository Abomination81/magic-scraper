"""A retained variant query does not prove which item supplied a fallback offer."""

import pytest
from test_catalogue_offer import GROUP, PICKER
from test_product_release import read

from magic_scraper import keychain_results
from magic_scraper.keychain import read_result


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(keychain_results, "ROOT", tmp_path / "results")


FALLBACK = '<meta itemprop="price" content="24"><meta itemprop="sku" content="0007">'
SELECTED = '<script type="application/json" data-selected-variant>{"id":"7","sku":"0007"}</script>'
REQUEST = "/product?variant=8"


@pytest.mark.parametrize(
    ("picker", "want"),
    [(PICKER, ["price"]), (SELECTED, ["sku"]), (SELECTED.replace(',"sku":"0007"', ""), ["price", "sku"])],
)
async def test_mismatched_picker_holds_fallback_offer(tmp_path, picker, want):
    result = await read(f"{GROUP}<main>{picker}{FALLBACK}</main>", original=REQUEST, want=want)
    assert result["sniper"]["identity_issue"] == "variant_changed"
    assert result["product_hold"]["reason"] == "different_item"
    assert "records" not in result["sections"] and "records" not in result["preview"]
    rid = result["run_id"]
    row = {"price": "24", "sku": "0007"}
    assert (await read_result(rid, "review_records"))["rows"] == [{key: row[key] for key in want}]
    with pytest.raises(ValueError, match="review required"):
        await read_result(rid, output_dir=str(tmp_path / "export"))
    assert (await read_result(rid, replay=True))["status"] == "unchanged"


async def test_raw_product_projection_cannot_clear_picker_mismatch():
    raw = """<script type="application/ld+json">{"@type":"Product","name":"Chair","description":"Dining",
        "sku":"0007","offers":{"price":"24","priceCurrency":"USD","availability":"InStock"}}</script>"""
    result = await read(raw + SELECTED, original=REQUEST, want=["sku", "price", "description"])
    assert result["sniper"]["selected_source"] != "product_details"
    assert result["product_hold"]["reason"] == "different_item"
    assert "records" not in result["sections"]


@pytest.mark.parametrize(
    "pickers",
    [
        PICKER + PICKER.replace("7", "8"),
        SELECTED.replace("7", "8") + SELECTED,
        SELECTED + PICKER.replace("7", "8"),
        SELECTED.replace("7", "8") + SELECTED.replace('"7"', '"8"'),
    ],
)
async def test_conflicting_primary_pickers_are_ambiguous(pickers):
    result = await read(GROUP + pickers + FALLBACK, original=REQUEST, strict=True)
    assert result["sniper"]["identity_issue"] == "ambiguous_selection"
    assert result["product_hold"]["reason"] == "conflicting_fields"
    assert result["strict"]["released_rows"] == 0
    assert (await read_result(result["run_id"], replay=True))["status"] == "unchanged"


@pytest.mark.parametrize(
    "secondary",
    [
        f"<aside>{PICKER}</aside>",
        f"<div hidden>{SELECTED}</div>",
        '<input type="hidden" name="id" value="7">',
        f"<quick-buy-drawer>{PICKER}</quick-buy-drawer>",
        f'<section class="related-products">{SELECTED}</section>',
        SELECTED.replace("data-selected-variant", "data-variant"),
        SELECTED.replace('"7"', "null"),
        PICKER.replace('{"id":7', "{invalid"),
    ],
)
async def test_unrelated_or_invalid_pickers_do_not_hold_matching_choice(secondary):
    chosen = SELECTED.replace("7", "8")
    result = await read(chosen + chosen + FALLBACK.replace("0007", "0008") + secondary, original=REQUEST)
    assert result["preview"]["records"] == [{"price": "24", "sku": "0008"}]
    assert "product_hold" not in result


async def test_explicit_table_paths_are_independent_of_product_on_same_page():
    table = """<table><tr><th>station</th><th>price</th></tr>
      <tr><td>A</td><td>11</td></tr><tr><td>B</td><td>13</td></tr></table>"""
    result = await read(
        table + FALLBACK + SELECTED,
        original=REQUEST,
        want=["station", "price"],
        field_paths={"station": "/station", "price": "/price"},
    )
    assert result["preview"]["records"] == [{"station": "A", "price": "11"}, {"station": "B", "price": "13"}]
    assert "product_hold" not in result


async def test_matching_picker_selects_requested_offer():
    result = await read(GROUP + PICKER.replace("7", "8"), original=REQUEST)
    assert result["preview"]["records"] == [{"sku": "0008", "price": "49.95"}]
    assert "product_hold" not in result
    assert (await read_result(result["run_id"], replay=True))["status"] == "unchanged"


@pytest.mark.parametrize("want", [["price"], ["sku", "price"]])
async def test_picker_id_agrees_but_exact_sku_disagrees(want):
    selected = SELECTED.replace('"7"', '"8"').replace("0007", "7")
    result = await read(FALLBACK + selected, original=REQUEST, want=want)
    assert "records" not in result["sections"]
    assert result["sniper"]["identity_issue"] == "sku_mismatch"
    assert result["product_hold"]["reason"] == "different_item"
    assert (await read_result(result["run_id"], replay=True))["status"] == "unchanged"


@pytest.mark.parametrize("key", ["sku", "/sku"])
@pytest.mark.parametrize("identifier", ["0007  XL", "GBP 100.20", "X&amp;Y"])
async def test_normalization_keeps_product_codes_opaque(key, identifier):
    import json

    data = {
        "@type": "Product",
        "sku": identifier,
        "name": "Lamp",
        "offers": {"price": "23", "availability": "InStock"},
    }
    html = '<script type="application/ld+json">' + json.dumps(data) + "</script>"
    result = await read(html, want={key: "text", "price": "number"}, normalize=True)
    assert result["preview"]["records"] == [{key: identifier, "price": 23}]
