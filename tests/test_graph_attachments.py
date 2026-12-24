"""Verified graph sources preserve all incoming edges while acquiring each file once."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from magic_scraper.attachments import AttachmentRequest, harvest_attachments
from magic_scraper.dataset_source import DatasetSource, DatasetInput
from magic_scraper.related import RelatedRequest, harvest_related
from magic_scraper.arcgis_access import ArcGISGraphAttachmentRead

import test_arcgis_associated as fixtures
from test_arcgis_associated import seed, preparation
from test_file_batch import rows
from test_native_access import options

associated_site = fixtures.associated_site
related_site = fixtures.related_site


async def graph_source(root, base, state, *, repair=False, capture=True, mode="form"):
    state["graph_files"] = {(1, 101): {1: b"child one", 2: b""}, (1, 104): {1: b"child two"}}
    source = await seed(root, base, state, mode)
    request = RelatedRequest(
        source_dir=str(source),
        depth=1,
        capture_attachment_metadata=capture,
        session_repair=preparation(root, base, state) if repair else None,
        **options(root),
    )
    out = root / "graph"
    result = await harvest_related(request, out)
    assert result["accepted"], result
    return out


@pytest.mark.parametrize("repair", [False, True])
async def test_graph_source_accepted_after_repair_wrapper(associated_site, tmp_path, repair):
    base, state, _ = associated_site
    out = await graph_source(tmp_path, base, state, repair=repair)
    source = DatasetSource(
        DatasetInput(path=str(out), kind="relations"),
        SimpleNamespace(max_input_bytes=1024**3, max_record_bytes=2000000, max_validation_seconds=30),
    )
    try:
        source.prepare()
        assert source.snapshot()["rows"] == 13
    finally:
        source.close()


@pytest.mark.parametrize("mode", ["form", "query", "header"])
async def test_graph_files_share_downloads_but_preserve_each_incoming_edge(associated_site, tmp_path, mode):
    base, state, _ = associated_site
    source = await graph_source(tmp_path, base, state, mode=mode)
    request = AttachmentRequest(
        source_dir=str(source),
        source_kind="relations",
        layer_url=base + "/FeatureServer/1",
        max_features_per_run=3,
        **options(tmp_path),
    )
    out = tmp_path / "files"
    before = len(state["calls"])
    for _ in range(12):
        result = await harvest_attachments(request, out)
        if result["accepted"]:
            break
    assert result["accepted"] and result["features"] == 11 and result["files"] == 3, result
    assert len(rows(out / "downloads/associations.jsonl")) == 6
    grants = {v["url"]: v["native_read"] for v in rows(out / "manifest.jsonl")}
    for row in rows(out / "downloads/files.jsonl"):
        item = row["item"]
        assert row["result"]["integrity"] == "local_sha256_and_http_framing"
        grant = ArcGISGraphAttachmentRead.model_validate(grants[item["url"]])
        assert grant.graph.layer == base + "/FeatureServer/1"
        assert (
            Path(row["file"]).read_bytes() == state["graph_files"][(1, grant.object_id)][grant.attachment_id]
        )
    assert all("/FeatureServer/0" not in w["path"] for w in state["calls"][before:])
    before = len(state["calls"])
    assert (await harvest_attachments(request, out))["requests_this_run"] == 0
    assert len(state["calls"]) == before


@pytest.mark.parametrize("mutation", ["uncaptured", "root", "unknown_layer", "edge_catalog"])
async def test_unverified_graph_authority_stops_before_network(associated_site, tmp_path, mutation):
    base, state, _ = associated_site
    source = await graph_source(tmp_path, base, state, capture=mutation != "uncaptured")
    layer = 0 if mutation == "root" else 99 if mutation == "unknown_layer" else 1
    if mutation == "edge_catalog":
        p = source / "edges.jsonl"
        values = rows(p)
        values[0]["source_object_id"] += 1000
        p.write_text("".join(json.dumps(v) + "\n" for v in values))
    request = AttachmentRequest(
        source_dir=str(source),
        source_kind="relations",
        layer_url=f"{base}/FeatureServer/{layer}",
        **options(tmp_path),
    )
    before = len(state["calls"])
    with pytest.raises(ValueError):
        await harvest_attachments(request, tmp_path / "files")
    assert len(state["calls"]) == before


async def test_graph_attachment_renewal_stays_bound_to_original_form(associated_site, tmp_path):
    base, state, _ = associated_site
    source = await graph_source(tmp_path, base, state, repair=True)
    state.update(expire_on="attachment_reads", expire_at=2)
    request = AttachmentRequest(
        source_dir=str(source),
        source_kind="relations",
        layer_url=base + "/FeatureServer/1",
        session_repair=preparation(tmp_path, base, state),
        **options(tmp_path),
    )
    before = len(state["calls"])
    result = await harvest_attachments(request, tmp_path / "files")
    assert result["accepted"] and result["session_repairs"][0]["status"] == "verified", result
    assert result["requests_this_run"] == len(state["calls"]) - before


@pytest.mark.parametrize("limit", ["max_items", "max_manifest_bytes", "max_line_bytes"])
async def test_graph_manifest_bounds_precede_download_and_allow_resume(associated_site, tmp_path, limit):
    base, state, _ = associated_site
    source = await graph_source(tmp_path, base, state)
    values = dict(source_dir=str(source), source_kind="relations", layer_url=base + "/FeatureServer/1")
    out = tmp_path / "files"
    request = AttachmentRequest(
        **values, **{limit: 128 if limit == "max_line_bytes" else 1}, **options(tmp_path)
    )
    before = len(state["calls"])
    partial = await harvest_attachments(request, out)
    assert not partial["accepted"] and partial["reason"].startswith("attachment_manifest_"), partial
    assert partial["inventoried_features"] == 11 and partial["phase"] == "download"
    assert not (out / "manifest.jsonl").exists() and not (out / "manifest.jsonl.tmp").exists()
    assert not any("/attachments/" in c["path"] for c in state["calls"][before:])
    result = await harvest_attachments(AttachmentRequest(**values, **options(tmp_path)), out)
    assert result["accepted"] and result["files"] == 3, result


async def test_graph_scope_seal_cannot_be_transplanted_and_query_delivery_is_private(
    associated_site, tmp_path
):
    from magic_scraper.downloads import DownloadRequest, download

    base, state, _ = associated_site
    source = await graph_source(tmp_path, base, state)
    request = AttachmentRequest(
        source_dir=str(source),
        source_kind="relations",
        layer_url=base + "/FeatureServer/1",
        token_transport="query",
        **options(tmp_path),
    )
    before = len(state["calls"])
    out = tmp_path / "files"
    assert (await harvest_attachments(request, out))["accepted"]
    assert all(
        c["query"].get("token") == state["token"]
        for c in state["calls"][before:]
        if "/attachments" in c["path"]
    )
    assert not any(state["token"].encode() in p.read_bytes() for p in out.rglob("*") if p.is_file())
    item = rows(out / "manifest.jsonl")[0]
    item["native_read"]["graph"]["edges_sha256"] = "0" * 64
    before = len(state["calls"])
    with pytest.raises(ValueError, match="integrity"):
        await download(
            DownloadRequest(url=item["url"], native_read=item["native_read"], **options(tmp_path)),
            tmp_path / "tampered.bin",
        )
    assert len(state["calls"]) == before


@pytest.mark.parametrize("mode", ["direct", "batch"])
async def test_completed_native_file_corrects_old_integrity_label_without_fetch(
    associated_site, tmp_path, mode
):
    from magic_scraper.downloads import DownloadRequest, download

    base, state, _ = associated_site
    source = await graph_source(tmp_path, base, state)
    out = tmp_path / "files"
    assert (
        await harvest_attachments(
            AttachmentRequest(
                source_dir=str(source),
                source_kind="relations",
                layer_url=base + "/FeatureServer/1",
                **options(tmp_path),
            ),
            out,
        )
    )["accepted"]
    file = rows(out / "downloads/files.jsonl")[0]
    item = next(row for row in rows(out / "manifest.jsonl") if row["url"] == file["item"]["url"])
    path = Path(file["file"])
    receipt_path = path.with_name(path.name + ".download.json")
    receipt = json.loads(receipt_path.read_text())
    receipt["integrity"] = "expected_git_sha1_verified"
    receipt_path.write_text(json.dumps(receipt))
    before = len(state["calls"])
    if mode == "direct":
        result = await download(
            DownloadRequest(url=item["url"], native_read=item["native_read"], **options(tmp_path)), path
        )
        assert result["status"] == "complete" and result["integrity"] == "local_sha256_and_http_framing"
    else:
        import sqlite3
        from magic_scraper.file_batch import download_batch, FileBatchOptions

        with sqlite3.connect(out / "downloads/files.sqlite3") as db:
            key, raw = db.execute("SELECT id,result FROM tasks WHERE id=?", (file["task"],)).fetchone()
            saved = json.loads(raw)
            saved["integrity"] = "expected_git_sha1_verified"
            db.execute("UPDATE tasks SET result=? WHERE id=?", (json.dumps(saved), key))
        result = await download_batch(
            out / "manifest.jsonl", out / "downloads", FileBatchOptions(**options(tmp_path))
        )
        assert result["accepted"] and result["requests_this_run"] == 0
        assert all(
            r["result"]["integrity"] == "local_sha256_and_http_framing"
            for r in rows(out / "downloads/files.jsonl")
        )
    assert json.loads(receipt_path.read_text())["integrity"] == "local_sha256_and_http_framing"
    assert len(state["calls"]) == before


async def test_graph_attachment_metadata_change_stops_before_inventory(associated_site, tmp_path):
    base, state, _ = associated_site
    source = await graph_source(tmp_path, base, state)
    state["graph_files"] = {}
    before = len(state["calls"])
    result = await harvest_attachments(
        AttachmentRequest(
            source_dir=str(source),
            source_kind="relations",
            layer_url=base + "/FeatureServer/1",
            **options(tmp_path),
        ),
        tmp_path / "files",
    )
    assert not result["accepted"] and result["phase"] == "source_changed", result
    assert result["reason"] == "graph_attachment_layer_metadata_changed"
    assert not any("/attachments" in c["path"] for c in state["calls"][before:])


async def test_old_repair_report_regenerates_on_completed_graph_reuse(associated_site, tmp_path):
    import sqlite3

    base, state, _ = associated_site
    out = await graph_source(tmp_path, base, state, repair=True)
    # Reproduce A29: wrapper updated report.json while meta.report retained the inner result.
    with sqlite3.connect(out / "relations.sqlite3") as db:
        report = json.loads(db.execute("SELECT value FROM meta WHERE key='report'").fetchone()[0])
        report.pop("session_repairs")
        db.execute("UPDATE meta SET value=? WHERE key='report'", (json.dumps(report),))
    limits = SimpleNamespace(max_input_bytes=1024**3, max_record_bytes=2000000, max_validation_seconds=30)
    source = DatasetSource(DatasetInput(path=str(out), kind="relations"), limits)
    try:
        with pytest.raises(ValueError, match="disagrees with checkpoint"):
            source.prepare()
    finally:
        source.close()
    before = len(state["calls"])
    result = await harvest_related(
        RelatedRequest(
            source_dir=str(tmp_path / "source"),
            depth=1,
            capture_attachment_metadata=True,
            session_repair=preparation(tmp_path, base, state),
            **options(tmp_path),
        ),
        out,
    )
    assert result["accepted"] and result["requests_this_run"] == 0 and len(state["calls"]) == before
    source = DatasetSource(DatasetInput(path=str(out), kind="relations"), limits)
    try:
        source.prepare()
        assert source.snapshot()["rows"] == 13
    finally:
        source.close()


async def test_automatic_graph_attachment_extraction_preserves_shared_parent_edges(associated_site, tmp_path):
    import io
    from magic_scraper.acquisition import acquire_site
    from magic_scraper.acquisition_spec import AcquisitionRequest
    from test_arcgis_associated import setup

    pa, pq = pytest.importorskip("pyarrow"), pytest.importorskip("pyarrow.parquet")
    base, state, _ = associated_site
    setup(tmp_path, base, state, "form")
    buffer = io.BytesIO()
    pq.write_table(pa.table({"value": range(101)}), buffer)
    state["graph_files"] = {(1, 101): {1: buffer.getvalue()}, (1, 104): {1: buffer.getvalue()}}
    req = AcquisitionRequest(
        discovery=dict(
            url=base + "/robots.txt",
            conventional_documents=False,
            recover_links=False,
            max_depth=0,
            **{k: v for k, v in options(tmp_path).items() if k != "max_seconds"},
        ),
        browser_jobs=[
            dict(
                url=base + "/prepare",
                browser="chromium",
                static_discovery=False,
                follow_links=False,
                max_action_depth=0,
                max_scroll_steps=0,
            )
        ],
        arcgis=dict(attachments=False, related_attachments=True, depth=1),
        follow_record_links=False,
        max_seconds=60,
    )
    out = tmp_path / "acquire"
    for _ in range(5):
        result = await acquire_site(req, out)
        if result["pipeline_exhausted"]:
            break
    jobs = rows(out / "jobs.jsonl")
    assert result["pipeline_exhausted"], jobs
    child = [j for j in jobs if j["kind"] == "attachments"]
    assert len(child) == 1 and child[0]["spec"]["source_kind"] == "relations"
    assert len(rows(Path(child[0]["artifacts"]["file_associations"]["path"]))) == 4
    extracted = [j for j in jobs if j["kind"] == "parquet"]
    assert len(extracted) == 1 and extracted[0]["result"]["rows"] == 202
    references = rows(out / "native-files.jsonl")
    assert len(references) == 2 and all(
        len(rows(Path(r["association_artifact"]["path"]))) == 4 for r in references
    )
    before = len(state["calls"])
    reused = await acquire_site(req, out)
    assert reused["requests_this_run"] == reused["stages_this_run"] == 0
    assert len(state["calls"]) == before
