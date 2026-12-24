"""Public scrape behavior on logically equivalent inputs and ambiguous price fields."""

import itertools

import httpx
import pytest

from magic_scraper import keychain_results as store
from magic_scraper.keychain import read_result
from magic_scraper.models import DiscoveryRequest
from magic_scraper.page_scrape import scrape_pages
from magic_scraper.transport import Transport


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "ROOT", tmp_path / "results")


async def extract(items, want=("sku", "price"), **options):
    def respond(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, json={"items": items})

    policy = DiscoveryRequest(
        url="https://fixture.test/items", allow_private=True, browser="off", delay=0, max_pages=2
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        return await scrape_pages(
            policy, transport=Transport(policy, client=client), want=list(want), use_memory=False, **options
        )


async def test_price_is_invariant_to_all_property_orders():
    item = {"sku": "L1", "name": "Lamp", "price": "$29.00", "shipping": {"price": "$4.99"}}
    first = ""
    for order in itertools.permutations(item):
        result = await extract([{k: item[k] for k in order}], key_field="sku", since_run=first)
        assert result["status"] == "ok"
        assert result["preview"]["records"][0]["price"] == 29, order
        if first:
            assert result["delta"]["changed"] == 0 and result["delta"]["unchanged"] == 1
        else:
            first = result["run_id"]


@pytest.mark.parametrize(
    "fields",
    [
        {"listPrice": "$100", "salePrice": "$60"},
        {"monthly": {"price": 12}, "annual": {"price": 120}},
        {"billing": {"price": 14}, "retail": {"price": 15}},
    ],
)
async def test_equally_plausible_prices_require_disambiguation(fields):
    result = await extract([{"sku": "x", **fields}])
    assert result["status"] == "partial" and "ambiguous_fields" in result["warnings"]
    assert result["preview"]["records"] == [{"sku": "x"}]
    assert len(result["sniper"]["ambiguous_fields"]["price"]) == 2
    assert result["sniper"]["field_confidence"]["price"] == 0
    assert result["quality"]["completeness"] == 0.5


@pytest.mark.parametrize(
    "fields",
    [
        {"stock": 8},
        {"shipping": {"price": "$2"}},
        {"revenue": 200},
        {"price": None, "shipping": {"price": 10}},
    ],
)
async def test_no_false_price_from_numeric_or_unrelated_fields(fields):
    out = await extract([{"sku": "x", **fields}], required_fields=["price"])
    assert out["status"] == "partial" and out["coverage"]["missing_fields"] == {"price": 1}
    assert out["preview"]["records"][0].get("price") is None


async def test_literal_and_nested_columns_are_distinct():
    row = {"shipping.price": "$1", "shipping": {"price": "$2"}, "price": "$8", "sku": "A"}
    out = await extract([row], ["sku", "price", "shipping.price", "/shipping/price"])
    assert out["status"] == "ok"
    data = out["preview"]["records"][0]
    assert (data["price"], data["shipping.price"], data["/shipping/price"]) == (8, 1, 2)


async def test_every_price_null_is_unmatched_even_without_required_fields():
    out = await extract([{"sku": "x", "price": None, "offer": {"price": 17}}])
    assert out["status"] == "partial"
    assert out["sniper"]["missing_fields"] == ["price"]
    assert out["sniper"]["field_confidence"]["price"] == 0
    assert out["preview"]["records"][0].get("price") is None


@pytest.mark.parametrize("column", ["priceChange", "priceHistory", "priceValidUntil", "priceCurrency"])
async def test_price_metadata_is_not_a_price(column):
    out = await extract([{"sku": "x", column: 8}])
    assert out["status"] == "partial" and out["sniper"]["missing_fields"] == ["price"]
    assert out["preview"]["records"] == [{"sku": "x"}]


async def test_late_column_does_not_turn_shipping_into_price():
    rows = [{"sku": str(i), "shipping": {"price": 2}} for i in range(50)]
    rows[-1]["price"] = 100
    out = await extract(rows, required_fields=["price"])
    assert out["status"] == "partial" and out["coverage"]["missing_fields"] == {"price": 49}
    assert (await read_result(out["run_id"], "records", offset=49))["rows"][0]["price"] == 100


async def test_ambiguous_projection_does_not_report_a_change():
    base = await extract([{"sku": "x", "price": 1}])
    out = await extract(
        [{"sku": "x", "salePrice": 2, "retailPrice": 1}], since_run=base["run_id"], key_field="sku"
    )
    assert out["delta"]["status"] == "unavailable"
    assert "changed_records" not in out["sections"]


async def test_explicit_pointer_selects_an_offer_in_a_list():
    row = {"sku": "P", "offers": [{"price": "$12.00"}, {"price": "$5.00"}]}
    out = await extract([row], ["sku", "/offers/1/price"])
    assert out["preview"]["records"][0]["/offers/1/price"] == 5
    assert out["sniper"]["field_pointers"]["/offers/1/price"] == "/offers/1/price"


async def test_invalid_values_are_not_silently_treated_as_prices():
    out = await extract([{"sku": "P", "price": "call us"}, {"sku": "Q", "price": 0}])
    assert out["status"] == "partial" and out["sniper"]["type_mismatches"] == {"price": 1}
    assert out["preview"]["records"] == [{"sku": "P", "price": None}, {"sku": "Q", "price": 0}]
    assert out["sniper"]["field_confidence"]["price"] == 0.5


async def test_no_silent_delta_after_field_source_changes():
    base = await extract([{"sku": "P", "price": 120}])
    out = await extract([{"sku": "P", "unitCost": 50}], since_run=base["run_id"], key_field="sku")
    assert out["delta"]["reason"] == "field_mapping_changed" and "changed_records" not in out["sections"]
