"""Strict review of synthetic responses through the compact page reader."""

import hashlib

import httpx
import pytest

from magic_scraper import keychain_results as store
from magic_scraper.models import DiscoveryRequest
from magic_scraper.page_audit import audit
from magic_scraper.page_delta import compute_delta
from magic_scraper.page_forms import saved_page
from magic_scraper.page_scrape import bounded_sections, scrape_pages
from magic_scraper.transport import Transport


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "ROOT", tmp_path / "runs")


async def collect(*pages, strict=True, **options):
    def respond(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        page = pages[int(request.url.params.get("page", 1)) - 1]
        return httpx.Response(200, html=page) if isinstance(page, str) else httpx.Response(200, json=page)

    policy = DiscoveryRequest(
        url="https://fixture.test/items", allow_private=True, delay=0, max_pages=len(pages), browser="off"
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        return await scrape_pages(
            policy, transport=Transport(policy, client=client), use_memory=False, strict=strict, **options
        )


@pytest.mark.parametrize("required", [["name"], ["name", "/seller/a~1b"]])
async def test_key_checks_count_empty_containers_as_missing_and_keep_zero_and_false(required):
    rows = [{"name": "A", "seller": {"a/b": value}} for value in (0, False, [], {})]
    result = await collect(
        {"items": rows}, key_field="/seller/a~1b", required_fields=required, expected_total=4
    )
    check = result["coverage"]
    assert check["missing_keys"] == 2 and check["unique_rows"] == 2 and not check["count_matches"]
    assert result["status"] == "partial" and "missing_record_keys" in result["strict"]["reasons"]
    assert "records" not in result["sections"]
    assert store.read_saved(result["run_id"], "review_records")["rows"] == rows
    issues = store.read_saved(result["run_id"], "record_issues")["rows"]
    assert [(issue["offset"], issue["missing_key"]) for issue in issues] == [(2, True), (3, True)]
    if "/seller/a~1b" in required:
        assert check["missing_fields"]["/seller/a~1b"] == check["missing_keys"]


@pytest.mark.parametrize("empty", [[], {}])
async def test_delta_requires_populated_keys_in_both_snapshots(empty):
    valid = {"items": [{"id": 0}, {"id": False}]}
    invalid = {"items": [{"id": empty}]}
    options = {"strict": False, "key_field": "id"}
    base = await collect(valid, **options)
    current = await collect(invalid, since_run=base["run_id"], **options)
    retry = await collect(valid, since_run=current["run_id"], **options)
    for result, source in ((current, "current"), (retry, "prior")):
        delta = result["delta"]
        assert delta["status"] == "unavailable" and delta["reason"] == "missing_key"
        assert delta["source"] == source
        assert not {"added_records", "changed_records", "removed_records"}.intersection(result["sections"])


@pytest.mark.parametrize("last, middle", [(3, 4), (4, 3)])
async def test_return_to_an_earlier_advertised_total_uses_the_final_observation(last, middle):
    pages = [
        {"page": i, "pages": 3, "total": total, "items": [{"id": i}]}
        for i, total in enumerate((last, middle, last), 1)
    ]
    result = await collect(*pages, want=["id"])
    check = result["coverage"]
    assert check["advertised_totals"] == [last, middle]
    assert check["advertised_rows"] == result["pagination"]["total"] == last
    assert check["advertised_count_matches"] == (last == 3)
    assert check["rows_outside_sample"] == last - 3
    assert ("advertised_count_mismatch" in result["warnings"]) == (last != 3)
    assert "advertised_total_changed" in result["strict"]["reasons"]
    assert result["strict"]["released_rows"] == 0


@pytest.mark.parametrize("explicit", [True, False])
async def test_type_errors_do_not_make_exact_names_or_explicit_paths_inferred(explicit):
    rows = [
        {"id": i, "price": value, "stats": {"count": value, "score": value}}
        for i, value in enumerate((1, 0, "unknown"))
    ]
    paths = {"qty": "/stats/count"}
    if explicit:
        paths["score"] = "/stats/score"
    result = await collect(
        {"items": rows},
        want={"id": "any", "price": "number", "qty": "number", "score": "number"},
        field_paths=paths,
    )
    assert result["sniper"]["type_mismatches"] == {"price": 1, "qty": 1, "score": 1}
    assert result["strict"].get("inferred_fields", []) == ([] if explicit else ["score"])
    assert ("inferred_field_mapping" in result["strict"]["reasons"]) == (not explicit)
    assert "type_mismatches" in result["strict"]["reasons"]
    assert result["sections"]["review_records"] == 3


async def test_rounded_confidence_does_not_hide_an_inferred_mapping():
    rows = [{"id": i, "stats": {"score": "unknown" if i else 0}} for i in range(500)]
    for paths in ({"score": "/stats/score"}, None):
        result = await collect({"items": rows}, want={"id": "any", "score": "number"}, field_paths=paths)
        assert result["sniper"]["field_confidence"]["score"] == 0.002
        assert result["strict"].get("inferred_fields", []) == ([] if paths else ["score"])
        assert "type_mismatches" in result["strict"]["reasons"]
        assert not result["strict"]["accepted"]


async def test_output_limit_between_product_and_evidence_keeps_candidate_for_review(monkeypatch):
    # Leave room for the product row but not its observations.
    monkeypatch.setattr(
        "magic_scraper.pages.progress.bounded_sections", lambda page, _: bounded_sections(page, 64)
    )
    result = await collect(
        '<main><meta itemprop="price" content="12"><meta itemprop="sku" content="A17"></main>',
        want=["price"],
    )
    assert result["stop"] == "extraction_output_limit" and result["status"] == "partial"
    assert "inconsistent_product_evidence" in result["strict"]["reasons"]
    assert result["strict"]["released_rows"] == 0 and "records" not in result["preview"]
    assert store.read_saved(result["run_id"], "review_records")["rows"] == [{"price": "12"}]


@pytest.mark.parametrize("excluded, limited", [(True, False), (False, True), (True, True)])
async def test_complete_projected_rows_cannot_clear_exclusions_or_a_page_limit(excluded, limited):
    candidates = [{"id": 0}, {"id": 2}]
    rows = [candidates[0], {"other": 1}, candidates[1]] if excluded else candidates
    result = await collect(
        {"page": 1, "pages": 2 if limited else 1, "items": rows},
        want=["id"],
        key_field="id",
        expected_total=2,
    )
    check = result["coverage"]
    assert check["count_matches"] and check["missing_fields"] == {"id": 0}
    assert check["more_pages"] == limited
    assert ("projection_excluded_rows" in result["strict"]["reasons"]) == excluded
    if not excluded:
        assert "page_limit" in result["strict"]["reasons"]
    assert result["strict"]["released_rows"] == 0 and "records" not in result["sections"]
    rid = result["run_id"]
    if excluded:
        assert store.read_saved(rid, "record_offsets")["rows"] == [0, 2]
    assert store.read_saved(rid, "review_records")["rows"] == candidates
    assert store.read_saved(rid, "raw_records")["rows"] == rows


def test_union_rejects_redacted_identities_instead_of_merging_unrelated_rows(tmp_path):
    path = tmp_path / "rows.html"
    path.write_text(
        "<table><tr><th>Key</th><th>Color</th></tr>"
        "<tr><td>101</td><td>blue</td></tr><tr><td>102</td><td>blue</td></tr></table>"
    )
    runs = [saved_page(str(path), "https://fixture.test/items")["run_id"] for _ in range(2)]
    assert [row["Key"] for row in store.read_saved(runs[0], "records")["rows"]] == ["[REDACTED]"] * 2
    comparison = audit(runs, ["Key"], compare=True)
    assert comparison["reference"]["missing_keys"] == comparison["candidate"]["missing_keys"] == 2
    with pytest.raises(ValueError, match="Identity must be present"):
        audit([runs[0]], ["Key"])


def test_whitespace_identity_is_missing_in_union_and_compare():
    runs = []
    for _ in range(2):
        root = store.start_run()
        store.save_index(root, {"status": "ok"}, store.write_sections(root, {"records": [{"id": " \t"}]}))
        runs.append(root.name)
    assert audit(runs, ["id"], compare=True)["reference"]["missing_keys"] == 1
    with pytest.raises(ValueError, match="Identity must be present"):
        audit(runs, ["id"])


def test_union_comparison_and_delta_validate_saved_json_before_redaction():
    valid = store.start_run()
    store.save_index(valid, {"status": "ok"}, store.write_sections(valid, {"records": [{"id": 1}]}))
    root = store.start_run()
    path = root / "records.jsonl"
    raw = b'{"id":1}\n{"id":2,"Key":1,"Key":2}\n'
    path.write_bytes(raw)
    receipt = dict(path=str(path), bytes=len(raw), rows=2, sha256=hashlib.sha256(raw).hexdigest())
    store.save_index(root, {"status": "ok"}, {"records": receipt})
    message = "Invalid saved JSON row at offset 1"
    with pytest.raises(ValueError, match=message):
        audit([root.name], ["id"])
    with pytest.raises(ValueError, match=message):
        audit([valid.name, root.name], ["id"], compare=True)
    with pytest.raises(ValueError, match=message):
        compute_delta([{"id": 1}], root.name, "id")
