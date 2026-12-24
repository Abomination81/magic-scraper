"""Bulk attachment count/page reconciliation, restart and acquisition against real HTTP."""

import sqlite3
from pathlib import Path

import pytest

from magic_scraper.attachments import AttachmentRequest, harvest_attachments
from magic_scraper.related import RelatedRequest, harvest_related
from magic_scraper.attachment_bulk_spec import AttachmentInventoryOptions
from magic_scraper.acquisition_arcgis import AcquisitionArcGISPolicy

import test_arcgis_associated as fixtures
from test_arcgis_associated import seed, preparation
from test_file_batch import rows
from test_native_access import options

associated_site = fixtures.associated_site
related_site = fixtures.related_site


async def source(root, site, *, n=11, files=1, mode="form"):
    base, state, graph = site
    graph.update(size=n, cap=1000)
    state.update(bulk=True, files={})
    state["graph_files"] = {
        (1, 101 + 3 * i): {aid: f"file-{i}-{aid}".encode() for aid in range(1, files + 1)} for i in range(n)
    }
    collected = await seed(root, base, state, mode)
    path = root / "graph"
    result = await harvest_related(
        RelatedRequest(source_dir=str(collected), depth=1, capture_attachment_metadata=True, **options(root)),
        path,
    )
    assert result["accepted"], result
    return dict(
        source_dir=str(path),
        source_kind="relations",
        layer_url=base + "/FeatureServer/1",
        respect_robots=False,
        **options(root),
    )


def inventory_calls(calls):
    return [c for c in calls if c["path"].endswith(("/attachments", "/queryAttachments"))]


def test_default_serialization_preserves_a30_contracts():
    for obj in (AttachmentRequest(source_dir="source"), AcquisitionArcGISPolicy()):
        assert not (set(obj.model_dump()) & set(AttachmentInventoryOptions.model_fields))


@pytest.mark.parametrize("mode", ["form", "query", "header"])
async def test_dense_bulk_reduces_requests_and_keeps_all_file_edges(associated_site, tmp_path, mode):
    base, state, _ = associated_site
    values = await source(tmp_path, associated_site, n=41, mode=mode)
    before = len(state["calls"])
    bulk = await harvest_attachments(
        AttachmentRequest(**values, inventory_strategy="bulk"), tmp_path / "bulk"
    )
    assert bulk["accepted"] and bulk["files"] == 41 and bulk["bulk_pages"] == 4, bulk
    calls = inventory_calls(state["calls"][before:])
    assert len(calls) == 6 and all(c["path"].endswith("/queryAttachments") for c in calls)
    assert bulk["requests_this_run"] == len(state["calls"]) - before
    associations = rows(tmp_path / "bulk/downloads/associations.jsonl")
    assert len(associations) == 82
    for r in rows(tmp_path / "bulk/downloads/files.jsonl"):
        info = r["item"]["provenance"]
        assert (
            Path(r["file"]).read_bytes()
            == state["graph_files"][(1, info["object_id"])][info["attachment_id"]]
        )
        assert info["bulk_inventory"]["response_sha256"]
    before = len(state["calls"])
    plain = await harvest_attachments(AttachmentRequest(**values), tmp_path / "plain")
    assert plain["accepted"] and len(inventory_calls(state["calls"][before:])) == 82
    before = len(state["calls"])
    reused = await harvest_attachments(
        AttachmentRequest(**values, inventory_strategy="bulk"), tmp_path / "bulk"
    )
    assert reused["accepted"] and reused["requests_this_run"] == 0 and len(state["calls"]) == before


@pytest.mark.parametrize("aliases", [False, True, "only"])
async def test_silent_caps_resume_from_actual_attachment_offsets(associated_site, tmp_path, aliases):
    base, state, _ = associated_site
    state.update(bulk_aliases=aliases, bulk_silent=True, bulk_cap=3)
    values = await source(tmp_path, associated_site, n=5, files=2)
    request = AttachmentRequest(**values, inventory_strategy="auto", max_requests=4)
    out = tmp_path / "bulk"
    first = await harvest_attachments(request, out)
    assert not first["accepted"] and first["bulk_pages"] == 2, first
    assert state["bulk_offsets"] == [0, 3]
    for _ in range(15):
        result = await harvest_attachments(request, out)
        if result["accepted"]:
            break
    assert result["accepted"] and result["files"] == 10, result
    assert state["bulk_offsets"] == [0, 3, 6, 9, 10] * 2
    assert state["bulk_counts"] == 2
    assert result["bulk_pages"] == 10
    assert len(rows(out / "bulk-inventory.jsonl")) == 12


@pytest.mark.parametrize(
    "fault",
    [
        "omitted_parent",
        "low_count",
        "duplicate",
        "foreign_parent",
        "no_progress",
        "terminal_flag",
        "alias_conflict",
        "changed_verify",
    ],
)
async def test_incomplete_or_contradictory_bulk_results_are_never_accepted(associated_site, tmp_path, fault):
    _, state, _ = associated_site
    state.update(bulk_fault=fault, bulk_silent=True, bulk_cap=3)
    values = await source(tmp_path, associated_site, n=4, files=2)
    result = await harvest_attachments(
        AttachmentRequest(**values, inventory_strategy="bulk"), tmp_path / "bulk"
    )
    assert not result["accepted"] and result["reason"], result
    if fault == "changed_verify":
        assert result["phase"] == "source_changed"
    else:
        assert result["phase"] == "inventory" and result["files"] == 0


async def test_zero_parents_are_independently_confirmed(associated_site, tmp_path):
    _, state, _ = associated_site
    values = await source(tmp_path, associated_site, n=5)
    for oid in (104, 107):
        state["graph_files"][(1, oid)] = {}
    before = len(state["calls"])
    result = await harvest_attachments(
        AttachmentRequest(**values, inventory_strategy="bulk"), tmp_path / "bulk"
    )
    assert result["accepted"] and result["files"] == 3, result
    empty = [c for c in state["calls"][before:] if c["path"].endswith("/attachments")]
    assert sorted(int(c["path"].split("/")[-2]) for c in empty) == [104, 104, 107, 107]


async def test_auto_falls_back_and_forced_bulk_explains_unsupported_capability(associated_site, tmp_path):
    _, state, _ = associated_site
    state["bulk_count_support"] = False
    values = await source(tmp_path, associated_site, n=4)
    before = len(state["calls"])
    auto = await harvest_attachments(
        AttachmentRequest(**values, inventory_strategy="auto"), tmp_path / "auto"
    )
    assert auto["accepted"] and auto["inventory_mode"] == "per_feature", auto
    assert not any(c["path"].endswith("/queryAttachments") for c in state["calls"][before:])
    forced = await harvest_attachments(
        AttachmentRequest(**values, inventory_strategy="bulk"), tmp_path / "forced"
    )
    assert not forced["accepted"] and forced["reason"] == "bulk_attachment_capabilities_unavailable"


@pytest.mark.parametrize("mutation", ["page", "count", "item", "member", "offset"])
async def test_corrupt_bulk_checkpoints_stop_before_network(associated_site, tmp_path, mutation):
    _, state, _ = associated_site
    state.update(bulk_cap=2, bulk_silent=True)
    values = await source(tmp_path, associated_site, n=7)
    out = tmp_path / "bulk"
    request = AttachmentRequest(**values, inventory_strategy="bulk", max_requests=4)
    assert not (await harvest_attachments(request, out))["accepted"]
    with sqlite3.connect(out / "attachments.sqlite3") as db:
        sql = {
            "page": "UPDATE bulk_pages SET body='{}' WHERE offset=0",
            "count": "UPDATE bulk_batches SET counts='{}'",
            "item": "DELETE FROM bulk_items WHERE aid=1 AND oid=101",
            "member": "UPDATE bulk_members SET expected=999 WHERE oid=101",
            "offset": "UPDATE bulk_pages SET offset=999 WHERE offset=0",
        }[mutation]
        db.execute(sql)
    before = len(state["calls"])
    with pytest.raises(ValueError):
        await harvest_attachments(request, out)
    assert len(state["calls"]) == before


async def test_page_and_inventory_limits_can_be_raised_without_new_generation(associated_site, tmp_path):
    _, state, _ = associated_site
    state.update(bulk_cap=2, bulk_silent=True)
    values = await source(tmp_path, associated_site, n=7)
    out = tmp_path / "bulk"
    limited = await harvest_attachments(
        AttachmentRequest(**values, inventory_strategy="bulk", max_bulk_pages=1), out
    )
    assert not limited["accepted"] and limited["reason"] == "bulk_attachment_page_limit"
    result = await harvest_attachments(AttachmentRequest(**values, inventory_strategy="bulk"), out)
    assert result["accepted"] and state["bulk_offsets"] == [0, 2, 4, 6, 7] * 2, result


async def test_bulk_page_renewal_preserves_offsets_and_original_source_probe(associated_site, tmp_path):
    base, state, _ = associated_site
    state.update(bulk_cap=2, bulk_silent=True)
    values = await source(tmp_path, associated_site, n=7)
    state.update(expire_on="attachment_reads", expire_at=3)
    before = len(state["calls"])
    result = await harvest_attachments(
        AttachmentRequest(
            **values,
            inventory_strategy="bulk",
            session_repair=preparation(tmp_path, base, state).model_copy(update={"respect_robots": False}),
        ),
        tmp_path / "bulk",
    )
    assert result["accepted"] and result["session_repairs"][0]["status"] == "verified", result
    assert result["requests_this_run"] == len(state["calls"]) - before
    assert state["bulk_offsets"] == [0, 2, 4, 6, 7] * 2


async def test_terminal_probe_rejects_an_understated_parent_count(associated_site, tmp_path):
    _, state, _ = associated_site
    state.update(bulk_cap=1, bulk_silent=True, bulk_fault="low_count")
    values = await source(tmp_path, associated_site, n=1, files=2)
    result = await harvest_attachments(
        AttachmentRequest(**values, inventory_strategy="bulk"), tmp_path / "bulk"
    )
    assert not result["accepted"] and result["reason"] == "bulk_attachment_page_exceeds_count_or_bound"
    assert state["bulk_offsets"] == [0, 1] and result["files"] == 0


async def test_http_truncation_is_not_protocol_pagination(associated_site, tmp_path):
    _, state, _ = associated_site
    state.update(bulk_extra_text="x" * 10000, bulk_silent=True)
    values = await source(tmp_path, associated_site, n=3)
    result = await harvest_attachments(
        AttachmentRequest(**values, inventory_strategy="bulk", max_response_bytes=2048), tmp_path / "bulk"
    )
    assert not result["accepted"] and result["reason"] == "attachment_response_body_truncated"
    assert state["bulk_offsets"] == [0] and result["bulk_pages"] == 0


async def test_inventory_byte_bound_preserves_committed_count_and_resumes(associated_site, tmp_path):
    _, state, _ = associated_site
    values = await source(tmp_path, associated_site, n=3)
    out = tmp_path / "bulk"
    result = await harvest_attachments(
        AttachmentRequest(**values, inventory_strategy="bulk", max_inventory_bytes=250), out
    )
    assert not result["accepted"] and "bytes_limit" in result["reason"], result
    with sqlite3.connect(out / "attachments.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM bulk_batches WHERE counts IS NOT NULL").fetchone()[0] == 1
    result = await harvest_attachments(AttachmentRequest(**values, inventory_strategy="bulk"), out)
    assert result["accepted"] and state["bulk_counts"] == 2, result


async def test_feature_metadata_bound_rolls_back_batch_and_resumes(associated_site, tmp_path):
    _, state, _ = associated_site
    state["bulk_extra_text"] = "x" * 700
    values = await source(tmp_path, associated_site, n=3, files=4)
    out = tmp_path / "bulk"
    result = await harvest_attachments(
        AttachmentRequest(**values, inventory_strategy="bulk", max_record_bytes=2048), out
    )
    assert not result["accepted"] and result["reason"] == "bulk_feature_inventory_bytes_limit", result
    assert result["inventoried_features"] == 0
    result = await harvest_attachments(
        AttachmentRequest(**values, inventory_strategy="bulk", max_record_bytes=8192), out
    )
    assert result["accepted"] and state["bulk_offsets"] == [0, 12, 0, 12], result


@pytest.mark.parametrize("delivery", ["header", "query"])
async def test_root_source_bulk_ignores_returned_urls_and_sanitizes_exports(
    associated_site, tmp_path, delivery
):
    base, state, graph = associated_site
    state.update(bulk=True, bulk_return_url=True, files={1: b"one", 2: b"two"})
    graph["cap"] = 1000
    path = await seed(tmp_path, base, state, "form")
    out = tmp_path / "bulk"
    result = await harvest_attachments(
        AttachmentRequest(
            source_dir=str(path), inventory_strategy="bulk", token_transport=delivery, **options(tmp_path)
        ),
        out,
    )
    assert result["accepted"] and result["files"] == 2, result
    assert not any(c["path"] == "/untrusted" for c in state["calls"])
    for p in (out / "manifest.jsonl", out / "bulk-inventory.jsonl", out / "downloads/files.jsonl"):
        assert state["token"] not in p.read_text()
    if delivery == "query":
        assert all(c["query"].get("token") == state["token"] for c in inventory_calls(state["calls"]))
