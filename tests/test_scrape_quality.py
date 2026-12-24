"""Coverage checks across HTTP pages, projections and saved result cursors."""

import os

import httpx
import pytest

from magic_scraper import keychain_results as store
from magic_scraper.keychain import read_result, scrape
from magic_scraper.models import DiscoveryRequest
from magic_scraper.page_recipes import recall_recipe
from magic_scraper.page_scrape import scrape_pages
from magic_scraper.transport import Transport


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "ROOT", tmp_path / "runs")


async def collect(*pages, **options):
    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        assert req.url.path == "/catalog"
        data = pages[int(req.url.params.get("page", 1)) - 1]
        if isinstance(data, str):
            return httpx.Response(200, text=data, headers={"Content-Type": "text/html"})
        return httpx.Response(200, json=data)

    policy = DiscoveryRequest(url="https://fixture.test/catalog", allow_private=True, delay=0, max_pages=5)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        options.setdefault("use_memory", False)
        return await scrape_pages(policy, transport=Transport(policy, client=client), **options)


def page(number, *ids, total=4):
    return {"page": number, "pages": 2, "total": total, "items": [{"id": i} for i in ids]}


async def test_short_response_cannot_delete_unseen_records():
    baseline = await collect(page(1, 1, 2), page(2, 3, 4))
    assert baseline["status"] == "ok"
    result = await collect(page(1, 1, 2), page(2, 3), since_run=baseline["run_id"], key_field="id")
    assert result["status"] == "partial" and "advertised_count_mismatch" in result["warnings"]
    assert result["coverage"]["rows_outside_sample"] == 1
    assert result["delta"]["removed"] is None and "removed_records" not in result["sections"]


async def test_overlapping_pages_keep_every_row_and_report_both_locations():
    result = await collect(page(1, 1, 2), page(2, 2, 3), expected_total=4)
    assert result["status"] == "partial" and result["sections"]["records"] == 4
    check = result["coverage"]
    assert check["unique_rows"] == 3 and check["duplicate_rows"] == 1 and not check["count_matches"]
    assert check["identity_inferred"] and check["overlapping_pages"] == [(1, 2)]
    assert (await read_result(result["run_id"], "record_issues"))["rows"] == [
        {"offset": 2, "page": 2, "first_offset": 1, "first_page": 1}
    ]


async def test_changed_total_survives_matching_final_count():
    result = await collect(page(1, 1, 2, total=5), page(2, 3, 4))
    assert result["coverage"]["advertised_totals"] == [5, 4]
    assert result["status"] == "partial" and "advertised_total_changed" in result["warnings"]


@pytest.mark.parametrize(
    "dataset",
    [
        {"items": [], "total": 3},
        {"items": [{"id": 1}], "meta": {"total": "3", "limit": 1}},
        {"results": [{"id": 1}], "pagination": {"total": 3}},
    ],
)
async def test_total_without_next_link_signals_an_incomplete_dataset(dataset):
    result = await collect(dataset)
    assert result["status"] == "partial" and "advertised_count_mismatch" in result["warnings"]
    assert result["coverage"]["advertised_rows"] == 3
    assert "continuation" not in result and result["pages"] == 1


async def test_zero_total_and_unrelated_order_total():
    empty = await collect({"items": [], "total": 0}, expected_total=0)
    assert empty["status"] == "ok" and empty["coverage"]["advertised_count_matches"]
    order = await collect({"items": [{"id": 42}], "total": 200, "currency": "USD"})
    assert order["status"] == "ok" and "advertised_rows" not in order["coverage"]


@pytest.mark.parametrize("items", [[], [{"id": 1}]])
async def test_unresolved_pagination_never_invents_next_request(items):
    result = await collect({"items": items, "has_next": True})
    assert result["status"] == "partial" and result["stop"] == "unresolved_pagination"
    assert result["coverage"]["more_pages"] and "continuation" not in result


async def test_required_fields_cover_late_missing_cells_and_preserve_zero_and_false():
    rows = [{"id": i, "stock": 0, "data": {"open": False}} for i in range(400)]
    rows[-1]["stock"] = " "
    rows[-1]["data"] = {}
    result = await collect({"items": rows}, required_fields=["stock", "/data/open"], key_field="id")
    assert result["status"] == "partial" and result["coverage"]["unique_rows"] == 400
    assert result["coverage"]["missing_fields"] == {"stock": 1, "/data/open": 1}
    issues = await read_result(result["run_id"], "record_issues")
    assert issues["rows"] == [{"offset": 399, "page": 1, "missing_fields": ["stock", "/data/open"]}]
    stats = await read_result(result["run_id"], "field_stats", contains="stock")
    assert stats["rows"] == [{"field": "stock", "rows": 400, "missing": 1, "populated": 399}]


async def test_nested_identity_and_bounded_issue_samples():
    result = await collect(
        {"items": [{"data": {"id": 0}}, {"data": {"id": 1}}] + [{"data": {}}] * 120},
        key_field="/data/id",
        expected_total=2,
    )
    assert result["coverage"]["count_matches"] and result["status"] == "partial"
    assert result["coverage"]["missing_keys"] == 120 and result["coverage"]["issues_truncated"]
    assert result["sections"]["record_issues"] == 100


async def test_projection_preserves_raw_and_output_ranges():
    result = await collect(
        {"page": 1, "pages": 2, "items": [{"name": "Oak"}, {"id": 2}]},
        {"page": 2, "pages": 2, "items": [{"name": "Elm"}]},
        want=["name"],
    )
    assert result["status"] == "partial" and result["sniper"]["excluded_rows"] == 1
    assert result["quality"]["completeness"] == 0.667
    rid = result["run_id"]
    pages = (await read_result(rid, "pages"))["rows"]
    assert pages[0]["ranges"]["raw_records"] == {"offset": 0, "rows": 2}
    assert pages[1]["ranges"]["records"] == {"offset": 1, "rows": 1}
    assert (await read_result(rid, "record_offsets"))["rows"] == [0, 2]
    assert (await read_result(rid, "raw_records"))["rows"][1] == {"id": 2}


async def test_unmatched_projection_is_reported():
    result = await collect({"items": [{"id": 42}]}, want=["colour"])
    assert result["status"] == "partial" and "requested_fields_unmatched" in result["warnings"]
    assert result["quality"]["completeness"] == 0


async def test_failed_quality_check_preserves_last_usable_recipe():
    url = "https://fixture.test/catalog"
    options = dict(use_memory=True, required_fields=["price"])
    await collect({"items": [{"id": 0, "price": 10}]}, **options)
    original = recall_recipe(url)
    assert original and original["fields"] == ["id", "price"]
    result = await collect({"items": [{"id": 0, "ad": True}]}, **options)
    assert result["status"] == "partial" and recall_recipe(url) == original
    assert result["recipe"]["saved"] is False


async def test_css_missing_entire_row_does_not_create_a_deletion():
    opts = dict(row="article", fields={"sku": "b"}, key_field="sku")
    html = "<article><b>A</b></article><article><b>B</b></article><article><b>C</b></article>"
    base = await collect(html, **opts)
    changed = html.replace("<b>B</b>", "<strong>B</strong>")
    result = await collect(changed, since_run=base["run_id"], **opts)
    assert result["status"] == "partial" and result["delta"]["removed"] is None
    assert result["coverage"]["empty_selector_rows"] == 1
    assert result["quality"]["completeness"] == 0.667
    info = (await read_result(result["run_id"], "pages"))["rows"][0]
    assert info["empty_selector_offsets"] == [1]
    assert result["sections"]["records"] == 2


async def test_unavailable_redacted_fields_are_not_scored_as_populated():
    result = await collect({"items": [{"id": 0, "api_key": "placeholder"}]}, required_fields=["api_key"])
    assert result["status"] == "partial" and result["quality"]["completeness"] == 0.5
    assert result["coverage"]["missing_fields"]["api_key"] == 1


@pytest.mark.parametrize("options", [{"expected_total": -1}, {"required_fields": [" "]}, {"key_field": " "}])
async def test_invalid_checks_rejected_before_fetch(options):
    with pytest.raises(ValueError):
        await scrape("https://fixture.test/", **options)


def large_section():
    path = store.start_run()
    records = [{"id": i, "text": "αβ" * 25} for i in range(12000)]
    store.save_index(path, {}, store.write_sections(path, {"records": records}))
    return path


async def test_strict_quarantines_partial_batch_without_delta_or_export(monkeypatch, tmp_path):
    data = {"items": [{"id": 0, "price": 0}, {"id": 1, "price": None}]}
    good = {"items": [{"id": 0, "price": 0}, {"id": 1, "price": 12}]}
    options = dict(strict=True, want=["id", "price"], key_field="id")
    initial = await collect(good, **options)
    assert initial["strict"]["accepted"] and initial["strict"]["released_rows"] == 2
    rejected = await collect(data, since_run=initial["run_id"], **options)
    assert rejected["status"] == "partial" and not rejected["strict"]["accepted"]
    assert "required_fields_missing" in rejected["strict"]["reasons"]
    assert "records" not in rejected["sections"] and rejected["strict"]["released_rows"] == 0
    assert rejected["delta"]["status"] == "unavailable"
    assert (await read_result(rejected["run_id"], "review_records"))["rows"] == data["items"]
    pages = (await read_result(rejected["run_id"], "pages"))["rows"]
    assert pages[0]["ranges"]["review_records"]["rows"] == 2
    retry = await collect(good, since_run=rejected["run_id"], **options)
    assert retry["delta"]["status"] == "unavailable" and "added_records" not in retry["sections"]

    async def reuse(*args, **kwargs):
        return rejected

    monkeypatch.setattr("magic_scraper.keychain.scrape_pages", reuse)
    path = tmp_path / "exports"
    result = await scrape("https://fixture.test/", output_dir=str(path), **options)
    assert "exported" not in result and not path.exists()
    with pytest.raises(ValueError, match="Strict review required"):
        await read_result(rejected["run_id"], output_dir=str(path))
    assert not path.exists()
    exported = await read_result(initial["run_id"], output_dir=str(path))
    assert exported["exported"]["section"] == "records" and exported["exported"]["rows"] == 2


async def test_strict_inference_requires_explicit_path():
    data = {"items": [{"id": "A", "offer": {"price": 25}}]}
    result = await collect(data, strict=True, want=["id", "price"])
    assert result["strict"]["inferred_fields"] == ["price"]
    exact = await collect(data, strict=True, want=["id", "/offer/price"])
    assert exact["strict"]["accepted"] and exact["preview"]["records"][0]["/offer/price"] == 25
    with pytest.raises(ValueError, match="strict requires"):
        await collect(data, strict=True)


async def test_strict_alias_selects_only_requested_path_and_never_substitutes():
    data = {"items": [{"price": 99, "offer": {"net/price": 18}}]}
    opts = {"want": ["price"], "strict": True}
    ok = await collect(data, field_paths={"price": "/offer/net~1price"}, **opts)
    assert ok["strict"]["accepted"] and ok["preview"]["records"] == [{"price": 18}]
    assert ok["sniper"]["field_pointers"] == {"price": "/offer/net~1price"}
    missing = await collect(data, field_paths={"price": "/offer/absent"}, **opts)
    assert not missing["strict"]["accepted"] and "records" not in missing["sections"]
    for path in ({"price": "not-a-pointer"}, {"price": "/a~b"}, {"missing": "/price"}):
        with pytest.raises(ValueError, match="field_paths"):
            await collect(data, field_paths=path, **opts)


async def test_strict_nullable_must_be_explicit_and_cannot_override_identity():
    data = {"items": [{"name": "Bread", "tag": "local"}, {"name": "Cake", "tag": None}]}
    opts = {"want": ["name", "tag"], "strict": True, "key_field": "name"}
    rejected = await collect(data, **opts)
    assert not rejected["strict"]["accepted"]
    accepted = await collect(data, nullable_fields=["tag"], **opts)
    assert accepted["strict"]["released_rows"] == 2 and accepted["preview"]["records"] == data["items"]
    for forbidden in (["name"], ["unknown"]):
        with pytest.raises(ValueError, match="nullable_fields"):
            await collect(data, nullable_fields=forbidden, **opts)


async def test_strict_product_requires_agreement():
    markup = '<main><meta itemprop="price" content="12"><meta itemprop="sku" content="A17"></main>'
    single = await collect(markup, strict=True, want=["price"])
    assert single["strict"]["single_source_fields"] == ["price"]
    agreed = await collect(
        markup + '<meta property="product:price:amount" content="12.00">', strict=True, want=["price"]
    )
    assert agreed["strict"]["accepted"] and agreed["sniper"]["source_counts"]["price"] == 2
    conflict = await collect(
        markup + '<meta property="product:price:amount" content="88">', strict=True, want=["price"]
    )
    assert "conflicting_fields" in conflict["strict"]["reasons"]
    evidence = (await read_result(conflict["run_id"], "product_evidence"))["rows"][0]
    assert evidence["observations"]["price"] == {"microdata": "12", "open_graph": "88"}


async def test_strict_matching_price_does_not_verify_unrelated_fields():
    markup = """<script type="application/ld+json">
    {"@type":"Product","sku":"S-123","offers":{"@type":"Offer","price":"24.00","priceCurrency":"USD","availability":"InStock"}}
    </script><body><main><h1>Desk</h1><strong>$24.00</strong></main></body>"""
    options = dict(strict=True, want=["sku", "price", "availability"])
    unverified = await collect(markup, **options)
    assert not unverified["strict"]["accepted"]
    assert set(unverified["strict"]["single_source_fields"]) == {"sku", "availability"}
    separate = markup.replace("</main>", "<p>S-123</p><p>In stock</p></main>")
    confirmed = await collect(separate, **options)
    assert confirmed["strict"]["accepted"]
    wrong = await collect(separate.replace("$24.00", "$42.00"), **options)
    assert not wrong["strict"]["accepted"]


async def test_indexed_filters_offsets_and_integrity(monkeypatch):
    path = large_section()
    count = 0
    original = store._verified_index

    def counted(*args):
        nonlocal count
        count += 1
        return original(*args)

    monkeypatch.setattr(store, "_verified_index", counted)
    for offset in (0, 1800, 8001, 11990, 12000, 13000):
        out = await read_result(path.name, "records", fields=["id"], offset=offset, limit=10)
        assert out["rows"] == [{"id": i} for i in range(offset, min(offset + 10, 12000))]
    if os.name == "posix":
        assert count == 1
    before = count
    result = await read_result(
        path.name, "records", offset=11000, fields=["id"], contains="11999", verify_full=True
    )
    assert result["rows"] == [{"id": 11999}] and count == before + 1
    file = path / "records.jsonl"
    stat = file.stat()
    with file.open("r+b") as stream:
        stream.write(b"!")
    os.utime(file, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    with pytest.raises(ValueError, match="changed"):
        await read_result(path.name, "records", offset=11990)


async def test_index_handles_a_record_spanning_several_blocks():
    root = store.start_run()
    records = [{"i": i} for i in range(250)]
    records[110] = {"text": "x" * (store.INDEX_BLOCK_BYTES * 3)}
    store.save_index(root, {}, store.write_sections(root, {"records": records}))
    chunk = await read_result(root.name, "records", offset=110, char_offset=12345)
    assert chunk["row_offset"] == 110 and chunk["next_char_offset"] > 12345
    assert (await read_result(root.name, "records", offset=111, limit=1))["rows"] == [{"i": 111}]


@pytest.mark.parametrize("field,fast", [("a", True), ("a:nth-child(1)", False)])
async def test_opt_in_fast_css_keeps_cursor_provenance_and_falls_back(field, fast):
    result = await collect(
        '<main><article><a href="/1">Desk</a></article></main><a rel="next" href="?page=2">Next</a>',
        '<main><article><a href="/2">Lamp</a></article></main>',
        row="main article",
        fields={"name": field, "url": field + "::attr(href)"},
        next_selector='a[rel="next"]',
        fast_css=True,
        key_field="url",
        required_fields=["name"],
        expected_total=2,
    )
    assert result["status"] == "ok" and result["pages"] == 2
    assert result["preview"]["records"] == [
        {"name": "Desk", "url": "https://fixture.test/1"},
        {"name": "Lamp", "url": "https://fixture.test/2"},
    ]
    info = (await read_result(result["run_id"], "pages"))["rows"]
    assert [p.get("fast_css", False) for p in info] == [fast, fast]
    assert info[1]["ranges"]["records"] == {"offset": 1, "rows": 1}
