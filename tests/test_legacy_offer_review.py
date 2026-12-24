"""Old archives can contain values from a sibling even when its SKU was correct."""

import pytest

from magic_scraper import keychain_results as store, offer_review, page_replay
from test_offer_binding import reference
from test_gtin_review import markup, read


@pytest.mark.parametrize("had_scope", [True, False, "version1"])
@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"price": "90.00"}, "price"),
        ({"price_currency": "USD"}, "price"),
        ({"availability": "InStock"}, "availability"),
        ({"availability": None}, "availability"),
        ({"sku": "OTHER"}, "sku"),
        ({"price": "89.9000"}, None),
    ],
)
async def test_legacy_merchant_review_needs_same_offer(monkeypatch, tmp_path, change, field, had_scope):
    monkeypatch.setattr(store, "ROOT", tmp_path)
    result = await read(markup())
    ref = reference(result)
    path = store.run_path(ref.run_id)
    index = store.load_index(path)
    assert index["sniper"].pop("offer_evidence_version") >= 2
    if had_scope == "version1":
        index["sniper"]["offer_evidence_version"] = 1
    if not had_scope:
        index["sniper"].pop("offer_scope")
    replay = page_replay._load(path, index)
    fresh = replay.sections
    fresh["product_details"][0].update(change)
    monkeypatch.setattr(offer_review, "_load", lambda *_: replay)
    review = offer_review._review_capture(path, index, ref)
    if field:
        assert review["status"] == review["fields"][field] == "unknown"
    else:
        assert review["status"] == "match"
    assert review["requests"] == 0
