"""A reference belongs to one capture and never makes a held record releasable."""

import json
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from magic_scraper import keychain, keychain_results as store
from magic_scraper.cli import main
from magic_scraper.offer_review import OfferReference
from test_product_release import read, CONFLICT


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "ROOT", tmp_path / "runs")


async def offer(*, want=None, extra=""):
    html = """<script type="application/ld+json">{"@type":"Product","sku":"0012","name":"Lamp",
    "offers":{"price":"9.00","priceCurrency":"USD","availability":"InStock"}}</script>"""
    result = await read(html + extra, want=want or ["sku", "price", "availability"])
    rid = result["run_id"]
    task = await keychain.read_result(rid, review_task=True)
    public_task = {
        k: v for k, v in task["data"].items() if k not in {"run_id", "snapshot_sha256", "url_sha256"}
    }
    assert "0012" not in str(public_task) and "9.00" not in str(public_task)
    return dict(
        run_id=rid,
        snapshot_sha256=task["data"]["snapshot_sha256"],
        source="merchant_feed",
        sku="0012",
        price="9",
        currency="USD",
        availability="in_stock",
        judgment="same",
    )


@pytest.mark.parametrize(
    ("changes", "expected", "price"),
    [
        ({}, "match", "match"),
        ({"currency": None}, "unknown", "unknown"),
        ({"currency": "EUR"}, "mismatch", "currency_mismatch"),
        ({"sku": "12"}, "mismatch", "unknown"),
        ({"availability": "custom"}, "unknown", "match"),
        ({"availability": "OutOfStock/InStock"}, "unknown", "match"),
        ({"availability": "https://schema.org.example/InStock"}, "unknown", "match"),
        ({"availability": "https://schema.org/OutOfStock/InStock"}, "unknown", "match"),
        ({"availability": "https://schema.org/InStock"}, "match", "match"),
        ({"availability": "http://schema.org/OutOfStock"}, "mismatch", "match"),
        ({"price": "8.999"}, "mismatch", "mismatch"),
        ({"judgment": "different"}, "wrong_item", None),
        ({"judgment": "uncertain"}, "unknown", None),
    ],
)
async def test_independent_offer_checks_identity_before_price(changes, expected, price):
    details = await offer()
    result = await keychain.read_result(
        details["run_id"], product_reference=OfferReference(**(details | changes))
    )
    assert result["status"] == expected and result["requests"] == 0
    assert result.get("fields", {}).get("price") == price


async def test_typed_sku_compares_original_identifier_without_disclosing_it():
    details = await offer(want={"sku": "number", "price": "number", "availability": "text"})
    rid = details["run_id"]
    assert (await keychain.read_result(rid, "records"))["rows"][0]["sku"] == 12
    match = await keychain.read_result(rid, product_reference=OfferReference(**details))
    assert match["status"] == "match"
    wrong = await keychain.read_result(rid, product_reference=OfferReference(**(details | {"sku": "12"})))
    assert wrong["status"] == "mismatch"
    assert wrong["fields"] == {"sku": "mismatch", "price": "unknown", "availability": "unknown"}
    for report in (match, wrong):
        assert "0012" not in json.dumps(
            {k: v for k, v in report.items() if k not in {"run_id", "snapshot_sha256"}}
        )


@pytest.mark.parametrize(
    "want",
    [
        ["sku", "/price", "availability"],
        ["/sku", "price", "/availability"],
        ["code", "Price", "availability"],
    ],
)
async def test_compares_projected_fields_by_source_pointer(want):
    details = await offer(want=want)
    result = await keychain.read_result(details["run_id"], product_reference=OfferReference(**details))
    assert result["status"] == "match"


@pytest.mark.parametrize(
    "want", [["price", "availability"], {"sku": "date", "price": "number", "availability": "text"}]
)
async def test_unprojected_or_invalid_sku_cannot_authorize_feed_comparison(want):
    details = await offer(want=want)
    result = await keychain.read_result(details["run_id"], product_reference=OfferReference(**details))
    assert result["fields"] == {"sku": "missing", "price": "unknown", "availability": "unknown"}


async def test_unmapped_price_stays_missing_even_with_a_captured_amount():
    details = await offer(want=["sku", "availability"])
    result = await keychain.read_result(details["run_id"], product_reference=OfferReference(**details))
    assert result["status"] == "incomplete"
    assert result["fields"]["price"] == "missing"


@pytest.mark.parametrize(
    ("property_name", "value", "field"),
    [
        ("price:currency", "EUR", "price"),
        ("price:amount", "88", "price"),
        ("availability", "OutOfStock", "availability"),
        ("sku", "12", "sku"),
    ],
)
async def test_conflicting_evidence_cannot_confirm_reference(property_name, value, field):
    details = await offer(extra=f'<meta property="product:{property_name}" content="{value}">')
    result = await keychain.read_result(details["run_id"], product_reference=OfferReference(**details))
    assert result["status"] == "unknown"
    assert result["fields"][field] == "unknown"
    if field == "sku":
        assert set(result["fields"].values()) == {"unknown"}


async def test_binding_integrity_and_review_is_read_only(tmp_path):
    one = await offer()
    two = await offer()
    with pytest.raises(ValueError, match="snapshot"):
        await keychain.read_result(one["run_id"], product_reference=OfferReference(**two))
    with pytest.raises(ValidationError):
        OfferReference(**(one | {"sku": 12}))
    with pytest.raises(ValueError, match="separately"):
        await keychain.read_result(one["run_id"], review_task=True, output_dir=str(tmp_path))
    with pytest.raises(ValueError, match="snapshot"):
        await keychain.read_result(
            one["run_id"], product_reference=OfferReference(**(one | {"snapshot_sha256": "f" * 64}))
        )
    (store.run_path(one["run_id"]) / "replay.json").write_text("{}")
    with pytest.raises(ValueError, match="snapshot"):
        await keychain.read_result(one["run_id"], review_task=True)


async def test_confirmed_wrong_candidate_is_not_released_by_comparison():
    held = await read(CONFLICT)
    ref = OfferReference(
        run_id=held["run_id"],
        snapshot_sha256=held["replay"]["snapshot_sha256"],
        source="reviewer",
        judgment="different",
    )
    check = await keychain.read_result(ref.run_id, product_reference=ref)
    assert check["status"] == "withheld" and check["held"] == 1 and check["released"] == 0
    assert (await keychain.read_result(ref.run_id, replay=True))["status"] == "unchanged"


async def test_candidate_advice_never_fetches_or_replaces_missing_item(monkeypatch):
    scraper = AsyncMock(return_value={"stop": "not_found", "status": "failed"})
    monkeypatch.setattr(keychain, "scrape_pages", scraper)
    target = "https://shop.test/offers/black-shoe/123456"
    result = await keychain.scrape(
        "https://shop.test/products/black-shoe/123456",
        listing_candidates=[target, "https://external.test/products/black-shoe/123456"],
    )
    assert [t["url"] for t in result["listing_suggestions"]] == [target]
    assert result["status"] == "failed" and scraper.await_count == 1
    assert not scraper.await_args.kwargs["replacement_url"]


def test_offline_ranking_cli(monkeypatch, capsys):
    monkeypatch.setattr(
        "sys.argv",
        [
            "scraper",
            "rank-listings",
            "https://shop.test/offers/black-shoe/00059",
            "https://shop.test/new/black-shoe/00059",
        ],
    )
    main()
    result = json.loads(capsys.readouterr().out)
    assert result["requests"] == 0 and result["suggestions"][0]["score"] == 100
