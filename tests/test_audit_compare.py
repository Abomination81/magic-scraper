"""Offline comparisons through the compact MCP catalog and saved-result store."""

import pytest

from magic_scraper import keychain_results as store
from magic_scraper.keychain import find_tools, read_result, run_tool
from magic_scraper.models import Observation
from magic_scraper.page_extract import Page
from magic_scraper.page_scrape import page_report
from magic_scraper.page_sniper import apply_sniper_schema


TOOL = "audit_saved_records"


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "ROOT", tmp_path / "runs")


def save(rows, *, pages=(), project=False, status="ok", **metadata):
    sections = {"records": []}
    for number, size in enumerate(pages, 1):
        start = len(sections["records"])
        page = Page("json")
        page.records("json", rows[start : start + size])
        url = f"https://fixture.test/list?page={number}"
        observation = Observation(url=url, requested_url=url, status_code=200)
        sections.setdefault("pages", []).append(page_report(url, observation, page, "fixture", sections))
        sections["records"].extend(page.sections["records"])
    if not pages:
        sections["records"] = rows
    assert sections["records"] == rows
    if project:
        metadata["sniper"] = apply_sniper_schema(sections, {"id": "any"}, method="json", kind="json")
    root = store.start_run()
    store.save_index(root, dict(status=status, **metadata), store.write_sections(root, sections))
    return root.name


def records(*ids):
    return [{"id": i} for i in ids]


async def compare(*ids, keys=None, **kwargs):
    return await run_tool(TOOL, dict(run_ids=list(ids), keys=keys or ["id"], compare=True, **kwargs))


async def test_catalog_and_equal_count_replacement_keep_both_locations():
    assert TOOL in (await find_tools())["available"]
    assert TOOL in [item["name"] for item in (await find_tools("pagination compare"))["matches"]]
    schema = (await find_tools(name=TOOL))["input"]
    assert set(schema["required"]) == {"run_ids", "keys"}
    assert schema["properties"]["compare"]["default"] is False

    download = save(records(10, 20, 30, 40, 50), pages=[5])
    listing = save(records(50, 20, 40, 10, 99), pages=[2, 0, 3])
    result = await compare(download, listing, expected_total=5)
    assert result["status"] == "partial" and result["ids_match"] is False
    assert (
        result["same_row_count"]
        and result["reference"]["count_matches"]
        and result["candidate"]["count_matches"]
    )
    assert (result["shared_ids"], result["missing_ids"], result["extra_ids"]) == (4, 1, 1)
    assert result["requests"] == 0 and not result["whole_site_complete"]
    expected = {
        "missing_ids": [dict(identity=[30], run_id=download, offset=2, page=1, page_offset=2)],
        "extra_ids": [dict(identity=[99], run_id=listing, offset=4, page=3, page_offset=2)],
    }
    assert result["preview"] == expected
    for section, entries in expected.items():
        assert (await read_result(result["run_id"], section))["rows"] == entries
        entry = entries[0]
        original = await read_result(entry["run_id"], "records", offset=entry["offset"], limit=1)
        assert original["rows"] == records(*entry["identity"])
    assert (await read_result(result["run_id"]))["missing_ids"] == 1

    union = await run_tool(TOOL, dict(run_ids=[download, listing], keys=["id"]))
    assert union["unique_rows"] == 6 and union["duplicate_rows"] == 4
    assert (await read_result(union["run_id"], "records"))["rows"] == records(10, 20, 30, 40, 50, 99)


async def test_composite_ids_ignore_payload_and_order_but_preserve_types():
    def record(site, value, note=""):
        return {"site": site, "uid": {"a/b": value}, "note": note}

    keys = ["site", "/uid/a~1b"]
    left = save([record("A", 0), record("B", 0), record("A", "00")])
    right = save([record("B", 0), record("A", "00"), record("A", 0, "changed")])
    result = await compare(left, right, keys=keys)
    assert result["status"] == "ok" and result["ids_match"] and result["shared_ids"] == 3
    assert not result["whole_site_complete"] and result["sections"] == {}
    strings = save([record("A", "0"), record("B", "0"), record("A", "00")])
    mixed = await compare(left, strings, keys=keys)
    assert "identity_types_differ" in mixed["warnings"] and mixed["shared_ids"] == 1
    assert mixed["preview"]["missing_ids"][0] == dict(
        run_id=left, offset=0, page=None, page_offset=None, identity=["A", 0]
    )


async def test_duplicate_and_missing_keys_are_local_to_each_input():
    left = save(records(1, 2, 1), pages=[2, 1])
    right = save(records(2, 2, 1, None, False, {}, " ", "[REDACTED]") + [{}], pages=[1, 8])
    result = await compare(left, right, expected_total=3)
    assert result["status"] == "partial" and result["ids_match"] is None
    assert result["missing_ids"] == result["extra_ids"] == 0
    for side in ("reference", "candidate"):
        assert result[side]["duplicate_rows"] == 1 and not result[side]["count_matches"]
    assert result["candidate"]["missing_keys"] == 6
    repeats = (await read_result(result["run_id"], "duplicates"))["rows"]
    assert [(row["run_id"], row["offset"], row["identity"]) for row in repeats] == [
        (left, 2, [1]),
        (right, 1, [2]),
    ]
    assert all(
        row["page"] == 2 and row["first"]["page"] == 1 and row["first"]["offset"] == 0 for row in repeats
    )
    invalid = (await read_result(result["run_id"], "missing_keys"))["rows"]
    assert [row["offset"] for row in invalid] == list(range(3, 9))


async def test_filtered_source_offsets_and_partial_input():
    left = save(records(1, 2))
    right = save([{"name": "skip"}, {"id": 1}, {}, {"id": 3}], pages=[2, 2], project=True, status="partial")
    result = await compare(left, right)
    assert result["scope"] == "observed_ids_only" and "incomplete_input" in result["warnings"]
    assert result["status"] == "partial" and result["ids_match"] is None
    entry = result["preview"]["extra_ids"][0]
    assert (entry["page"], entry["page_offset"], entry["offset"], entry["source_offset"]) == (2, 0, 1, 3)
    assert entry["source_section"] == "raw_records" and entry["source_page_offset"] == 1
    assert (await read_result(right, entry["source_section"], offset=entry["source_offset"]))[
        "rows"
    ] == records(3)

    root = store.run_path(right)
    index = store.load_index(root)
    index["sections"].update(store.write_sections(root, {"record_offsets": [0, 1]}))
    store.save_index(root, {"status": "partial", "sniper": index["sniper"]}, index["sections"])
    assert (await compare(left, right))["status"] == "failed"


@pytest.mark.parametrize(
    "metadata", [{"status": "partial"}, {"coverage": {"more_pages": True}}, {"continuation": {}}]
)
async def test_matching_samples_do_not_clear_incomplete_inputs(metadata):
    result = await compare(save(records(1)), save(records(1), **metadata))
    assert result["status"] == "partial" and "incomplete_input" in result["candidate"]["warnings"]
    assert result["ids_match"] is None and not result["whole_site_complete"]


@pytest.mark.parametrize("keys", [["id"], ["/id"]])
async def test_unusable_or_incompatible_identity_does_not_invent_differences(keys):
    left = save(records(1, 2), sniper={"field_pointers": {"id": "/customer/id"}})
    for right, warning in (
        (save([{"name": "A"}]), "no_usable_ids"),
        (save(records(1, 2), sniper={"field_pointers": {"id": "/order/id"}}), "field_mapping_changed"),
        (save(records(1), sniper={"ambiguous_fields": {"id": ["a", "b"]}}), "uncertain_field_mapping"),
    ):
        result = await compare(left, right, keys=keys)
        assert result["status"] == "partial" and warning in result["warnings"]
        assert result["missing_ids"] is result["extra_ids"] is result["ids_match"] is None
        assert "missing_ids" not in result["sections"] and "extra_ids" not in result["sections"]


async def test_different_saved_queries_do_not_imply_the_same_selection():
    left = save(records(1, 2), query={"year": 2020})
    right = save(records(1, 2), query={"year": 2021})
    result = await compare(left, right)
    assert result["status"] == "partial" and "source_query_changed" in result["warnings"]
    assert result["ids_match"] is None


async def test_strict_hold_and_bad_pair_rejected():
    a, b = save(records(1)), save(records(2))
    held = save(records(1), strict={"accepted": False})
    for pair in ((a,), (a, a), (a, b, held), (a, held), (a, save([]))):
        assert (await compare(*pair))["status"] == "failed"
    assert (await compare(a, b, keys=["id", "id"]))["status"] == "failed"


@pytest.mark.parametrize("section", ["records", "pages", "record_offsets"])
async def test_verify_consumed_receipts_even_for_same_size_tampering(section):
    left = save(records(1))
    right = save([{"id": 1}, {}, {"id": 3}], pages=[3], project=True)
    file = store.run_path(right) / f"{section}.jsonl"
    raw = file.read_bytes()
    file.write_bytes(raw.replace(b"0", b"1", 1) if section != "records" else raw.replace(b"3", b"4", 1))
    assert file.read_bytes() != raw and file.stat().st_size == len(raw)
    assert (await compare(left, right))["status"] == "failed"


async def test_reject_bad_counts_and_noncontiguous_page_ranges():
    left = save(records(1, 2))
    right = save(records(1, 2), pages=[1, 1])
    root = store.run_path(right)
    sections = store.load_index(root)["sections"]
    sections["records"]["rows"] = 1
    store.save_index(root, {"status": "ok"}, sections)
    assert (await compare(left, right))["status"] == "failed"
    sections["records"]["rows"] = 2
    sections.update(
        store.write_sections(root, {"pages": [{"ranges": {"records": {"offset": 1, "rows": 1}}}]})
    )
    store.save_index(root, {"status": "ok"}, sections)
    assert (await compare(left, right))["status"] == "failed"


async def test_large_differences_stay_readable_by_cursor():
    left = save(records(*range(300)))
    right = save(records(*range(300, 600)))
    result = await compare(left, right)
    assert len(store.encode(result)) <= store.REPLY_CHARS
    assert result["sections"] == {"missing_ids": 300, "extra_ids": 300}
    assert len(result["preview"]["extra_ids"]) < 300
    for section, last in (("missing_ids", 299), ("extra_ids", 599)):
        tail = await read_result(result["run_id"], section, offset=299)
        assert tail["rows"][0]["identity"] == [last] and tail["rows"][0]["offset"] == 299


async def test_long_id_skips_preview_and_survives_in_the_section():
    value = "x" * 4000
    result = await compare(save(records(value)), save(records("replacement")))
    assert len(store.encode(result)) <= store.REPLY_CHARS
    assert "missing_ids" not in result["preview"]
    assert (await read_result(result["run_id"], "missing_ids"))["rows"][0]["identity"] == [value]
