"""Real HTTP, file and SQLite checks for queues and ArcGIS attachment acquisition."""

import asyncio
import hashlib
import json
import re
import sqlite3
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from filelock import FileLock

from magic_scraper.attachments import AttachmentRequest, harvest_attachments
from magic_scraper.file_batch import FileBatchOptions, download_batch, plan_downloads
from magic_scraper.harvest import HarvestRequest, harvest
from magic_scraper.recipes import CollectionRecipe


@pytest.fixture
def attachment_site():
    data = {1: bytes(range(256)) * 768, 2: b"", 3: b"%PDF-1.4\n" + b"f" * 65564}
    state = {
        "calls": [],
        "data": data,
        "ids": [7, 13, 31],
        "mode": "normal",
        "slow": False,
        "files_started": threading.Event(),
        "release": threading.Event(),
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            u = urlsplit(self.path)
            q = {k.lower(): v[0] for k, v in parse_qs(u.query).items()}
            state["calls"].append({"path": u.path, "range": self.headers.get("Range"), "query": q})
            headers, status = {}, 200
            if u.path == "/robots.txt":
                body, kind = b"User-agent: *\nDisallow: /denied\n", "text/plain"
            elif u.path == "/rate":
                body, kind, status = b"", "text/plain", 429
                headers["Retry-After"] = "60"
            elif u.path.endswith("/FeatureServer/0"):
                body = {
                    "name": "Documents",
                    "objectIdField": "OID",
                    "maxRecordCount": 200,
                    "capabilities": "Query",
                    "type": "Feature Layer",
                    "hasAttachments": state["mode"] != "none",
                    "fields": [
                        {"name": "OID", "type": "esriFieldTypeOID"},
                        {"name": "name", "type": "esriFieldTypeString"},
                    ],
                    "advancedQueryCapabilities": {"supportsOrderBy": True},
                    "editingInfo": {"lastEditDate": 100},
                }
                kind = "application/json"
            elif u.path.endswith("/query"):
                ids = state["ids"]
                if q.get("where") == "1=0":
                    ids = []
                if "objectids" in q:
                    ids = [i for i in ids if i in map(int, q["objectids"].split(","))]
                if q.get("returncountonly") == "true":
                    body = {"count": len(ids)}
                elif q.get("returnidsonly") == "true":
                    body = {"objectIdFieldName": "OID", "objectIds": ids}
                else:
                    body = {"features": [{"attributes": {"OID": i, "name": f"record {i}"}} for i in ids]}
                kind = "application/json"
            elif re.search(r"/\d+/attachments$", u.path):
                oid = int(u.path.split("/")[-2])
                aids = {7: [1, 2], 13: [], 31: [3]}[oid]
                infos = [
                    {
                        "id": i,
                        "name": f"../../file {i}.pdf",
                        "size": len(data[i]),
                        "contentType": "application/octet-stream",
                    }
                    for i in aids
                ]
                if state["mode"] == "swap" and oid == 31:
                    infos[0]["id"] = 30
                if state["mode"] == "size" and oid == 31:
                    infos[0]["size"] += 1
                if state["mode"] == "duplicate" and infos:
                    infos += infos[:1]
                body = {"attachmentInfos": infos}
                if state["mode"] == "error":
                    body = {"error": {"code": 499, "message": "Token required"}}
                if state["mode"] == "truncated":
                    body["exceededTransferLimit"] = True
                kind = "application/json"
            else:
                aid = int(u.path.rsplit("/", 1)[-1])
                body, kind = data[aid], "application/octet-stream"
                state["files_started"].set()
                if state["slow"]:
                    state["release"].wait(10)
                headers["ETag"] = '"file-' + str(aid) + '"'
                start = int(self.headers.get("Range", "bytes=0-").split("=")[1].split("-")[0])
                if self.headers.get("Range"):
                    if start >= len(body):
                        status, body = 416, b""
                        headers["Content-Range"] = f"bytes */{len(data[aid])}"
                    else:
                        status, body = 206, body[start:]
                        headers["Content-Range"] = f"bytes {start}-{len(data[aid]) - 1}/{len(data[aid])}"
            if isinstance(body, dict):
                body = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        state["release"].set()
        server.shutdown()
        server.server_close()
        thread.join()


def options(**changes):
    return FileBatchOptions(allow_private=True, delay=0, **changes)


def manifest(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def rows(path):
    return [json.loads(x) for x in path.read_text().splitlines()]


async def source(base, path):
    done = await harvest(
        HarvestRequest(recipe=CollectionRecipe(url=base + "/FeatureServer/0"), allow_private=True, delay=0),
        path,
    )
    assert done["status"] == "complete" and done["records"] == 3
    return path


def attachment_request(path, **changes):
    return AttachmentRequest(source_dir=str(path), allow_private=True, delay=0, **changes)


async def test_queue_preserves_duplicate_associations_and_reuses_verified_files(attachment_site, tmp_path):
    base, state = attachment_site
    first = {"url": base + "/file/1", "expected_sha256": hashlib.sha256(state["data"][1]).hexdigest()}
    m = manifest(
        tmp_path / "files.jsonl",
        [
            dict(first, provenance={"record": 7}),
            dict(first, provenance={"record": 13}),
            {"url": base + "/file/2"},
        ],
    )
    out = tmp_path / "out"
    partial = await download_batch(m, out, options(max_files_per_run=1))
    assert not partial["accepted"] and partial["states"]["complete"] == 1
    done = await download_batch(m, out, options())
    assert done["accepted"] and done["files"] == 2 and done["manifest"]["associations"] == 3
    records = rows(out / "associations.jsonl")
    assert records[0]["file"] == records[1]["file"]
    assert [r["item"].get("provenance") for r in records[:2]] == [{"record": 7}, {"record": 13}]
    assert Path(records[0]["file"]).read_bytes() == state["data"][1]
    before = len(state["calls"])
    reuse = await download_batch(m, out, options())
    assert reuse["accepted"] and reuse["requests_this_run"] == 0 and before == len(state["calls"])


async def test_queue_partial_range_resume_and_exact_received_budget(attachment_site, tmp_path):
    base, state = attachment_site
    m = manifest(tmp_path / "m.jsonl", [{"url": base + "/file/1"}])
    out = tmp_path / "out"
    first = await download_batch(m, out, options(max_total_bytes=50000, respect_robots=False))
    assert first["stored_payload_bytes"] == 50000 and not first["accepted"]
    assert first["body_bytes_received_this_run"] == 65536
    final = await download_batch(m, out, options(respect_robots=False))
    assert final["accepted"] and state["calls"][-1]["range"] == "bytes=50000-"
    assert final["stored_payload_bytes"] == len(state["data"][1])


async def test_manifest_conflicts_rollback_before_any_network(attachment_site, tmp_path):
    base, state = attachment_site
    m = manifest(
        tmp_path / "m",
        [{"url": base + "/file/1", "expected_size": 12}, {"url": base + "/file/1", "expected_size": 13}],
    )
    out = tmp_path / "out"
    with pytest.raises(ValueError, match="Conflicting"):
        await download_batch(m, out, options())
    assert state["calls"] == []
    with sqlite3.connect(out / "files.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
    manifest(m, [{"url": base + "/file/1"}])
    assert (await download_batch(m, out, options()))["accepted"]


@pytest.mark.parametrize("mutation", ["manifest", "payload", "association", "symlink"])
async def test_queue_rejects_changed_or_corrupt_generation(attachment_site, tmp_path, mutation):
    base, _ = attachment_site
    m = manifest(tmp_path / "m", [{"url": base + "/file/1"}])
    out = tmp_path / "out"
    assert (await download_batch(m, out, options()))["accepted"]
    record = rows(out / "associations.jsonl")[0]
    if mutation == "manifest":
        manifest(m, [{"url": base + "/file/3"}])
    elif mutation == "payload":
        with Path(record["file"]).open("r+b") as stream:
            stream.write(b"WRONG")
    elif mutation == "association":
        with sqlite3.connect(out / "files.sqlite3") as db:
            db.execute("UPDATE associations SET item='{}'")
    else:
        payload = Path(record["file"])
        saved = tmp_path / "saved"
        payload.rename(saved)
        payload.symlink_to(saved)
    with pytest.raises(ValueError):
        await download_batch(m, out, options())


async def test_expected_size_and_checksum_never_false_complete(attachment_site, tmp_path):
    base, state = attachment_site
    for n, constraint in enumerate(
        (
            {"expected_size": len(state["data"][1]) + 1},
            {"expected_sha256": "0" * 64},
        )
    ):
        m = manifest(tmp_path / f"m{n}", [{"url": base + "/file/1", **constraint}])
        out = tmp_path / f"out{n}"
        result = await download_batch(m, out, options())
        assert not result["accepted"]
        assert set(result["states"]) == ({"size_mismatch"} if n == 0 else {"checksum_mismatch"})


async def test_cooldown_persists_across_queue_children_and_invocations(attachment_site, tmp_path):
    base, state = attachment_site
    urls = [base + "/rate"]
    m = manifest(tmp_path / "m", [{"url": u} for u in urls])
    out = tmp_path / "out"
    first = await download_batch(m, out, options())
    assert first["states"] == {"rate_limited": 1}
    before = len(state["calls"])
    second = await download_batch(m, out, options(retry_failed=True))
    assert not second["accepted"] and second["requests_this_run"] == 0 and len(state["calls"]) == before


async def test_limits_empty_queue_lock_and_planning(tmp_path):
    m = manifest(tmp_path / "m", [])
    out = tmp_path / "out"
    assert (await download_batch(m, out, options()))["accepted"]
    with FileLock(out / "files.lock"):
        assert (await download_batch(m, out, options()))["status"] == "busy"
    report = tmp_path / "discovery.json"
    report.write_text(
        json.dumps(
            {
                "graph": {
                    "nodes": [
                        {
                            "id": "a",
                            "kind": "download",
                            "url": "https://example.com/data.csv",
                            "evidence_ids": ["ev1"],
                        },
                        {
                            "id": "b",
                            "kind": "download",
                            "url": "https://example.com/data.csv?token=%5BREDACTED%5D",
                        },
                        {"id": "c", "kind": "page", "url": "https://example.com/"},
                    ]
                }
            }
        )
    )
    planned = plan_downloads(report, tmp_path / "planned.jsonl")
    assert planned["manifest"]["rows"] == 1 and len(planned["skipped"]) == 1
    assert rows(tmp_path / "planned.jsonl")[0]["provenance"]["evidence_ids"] == ["ev1"]
    m.write_text('{"url":"https://example.com/a","url":"https://example.com/b"}\n')
    with pytest.raises(ValueError, match="Duplicate"):
        await download_batch(m, tmp_path / "invalid", options())


async def test_attachment_inventory_files_and_verification_resume(attachment_site, tmp_path):
    base, state = attachment_site
    src = await source(base, tmp_path / "source")
    out = tmp_path / "attachments"
    first = await harvest_attachments(attachment_request(src, max_features_per_run=1), out)
    assert first["phase"] == "inventory" and first["inventoried_features"] == 1
    second = await harvest_attachments(attachment_request(src, max_files_per_run=1), out)
    assert second["phase"] == "download" and second["batch"]["states"]["complete"] == 1
    done = await harvest_attachments(attachment_request(src), out)
    assert done["accepted"] and done["files"] == 3 and done["verified_features"] == 3
    for row in rows(out / "downloads/associations.jsonl"):
        aid = row["item"]["provenance"]["attachment_id"]
        assert Path(row["file"]).read_bytes() == state["data"][aid]
        assert Path(row["file"]).is_relative_to(out)
    before = len(state["calls"])
    reuse = await harvest_attachments(attachment_request(src), out)
    assert reuse["accepted"] and reuse["requests_this_run"] == 0 and len(state["calls"]) == before


@pytest.mark.parametrize("mode", ["error", "duplicate", "truncated"])
async def test_attachment_errors_and_truncation_not_empty_success(attachment_site, tmp_path, mode):
    base, state = attachment_site
    src = await source(base, tmp_path / "source")
    state["mode"] = mode
    result = await harvest_attachments(attachment_request(src), tmp_path / "out")
    assert not result["accepted"] and result["inventoried_features"] == 0 and result["reason"]


@pytest.mark.parametrize("mode", ["swap", "size"])
async def test_attachment_membership_or_metadata_change_after_download(attachment_site, tmp_path, mode):
    base, state = attachment_site
    src = await source(base, tmp_path / "source")
    out = tmp_path / "out"
    first = await harvest_attachments(attachment_request(src, max_features_per_run=3), out)
    assert first["phase"] == "verify" and first["batch"]["accepted"]
    state["mode"] = mode
    changed = await harvest_attachments(attachment_request(src), out)
    assert changed["status"] == "source_changed" and not changed["accepted"]
    assert changed["batch"]["accepted"] and changed["files"] == 3


async def test_attachment_source_corruption_rejected_before_network(attachment_site, tmp_path):
    base, state = attachment_site
    src = await source(base, tmp_path / "source")
    before = len(state["calls"])
    with sqlite3.connect(src / "job.sqlite3") as db:
        db.execute("DELETE FROM arcgis_ids WHERE phase='verify' AND oid=13")
    with pytest.raises(ValueError, match="inventories disagree"):
        await harvest_attachments(attachment_request(src), tmp_path / "out")
    assert len(state["calls"]) == before


async def test_killed_file_queue_process_resumes(attachment_site, tmp_path):
    base, state = attachment_site
    m = manifest(tmp_path / "m", [{"url": base + "/file/1"}, {"url": base + "/file/3"}])
    opts = tmp_path / "options.json"
    opts.write_text(options().model_dump_json())
    out = tmp_path / "out"
    state["slow"] = True
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "magic_scraper",
        "download-batch",
        str(m),
        "--options",
        str(opts),
        "--out",
        str(out),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert await asyncio.to_thread(state["files_started"].wait, 10)
        proc.kill()
        await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.communicate()
        state["slow"] = False
        state["release"].set()
    done = await download_batch(m, out, options())
    assert done["accepted"] and done["files"] == 2


async def test_cumulative_payload_bound_can_be_raised_without_losing_bytes(attachment_site, tmp_path):
    base, state = attachment_site
    m = manifest(tmp_path / "m", [{"url": base + "/file/1"}, {"url": base + "/file/3"}])
    out = tmp_path / "out"
    limited = await download_batch(m, out, options(max_output_bytes=100_000))
    assert not limited["accepted"] and limited["stored_payload_bytes"] <= 100_000
    complete = await download_batch(m, out, options())
    assert complete["accepted"] and complete["stored_payload_bytes"] == len(state["data"][1]) + len(
        state["data"][3]
    )


async def test_no_attachments_layer_has_explicit_zero_file_completion(attachment_site, tmp_path):
    base, state = attachment_site
    state["mode"] = "none"
    src = await source(base, tmp_path / "source")
    done = await harvest_attachments(attachment_request(src), tmp_path / "out")
    assert done["accepted"] and done["files"] == 0 and done["verified_features"] == 3
    assert not any("/attachments" in r["path"] for r in state["calls"])


async def test_attachment_authentication_failure_is_durable(attachment_site, tmp_path):
    base, state = attachment_site
    src = await source(base, tmp_path / "source")
    state["mode"] = "error"
    out = tmp_path / "out"
    first = await harvest_attachments(attachment_request(src), out)
    assert first["reason"] == "arcgis_authentication_required"
    state["mode"] = "normal"
    second = await harvest_attachments(attachment_request(src), out)
    assert not second["accepted"] and second["reason"] == "fetch:authentication_required"
    repaired = await harvest_attachments(attachment_request(src, retry_failed=True), out)
    assert repaired["accepted"]


async def test_attachment_budget_stop_does_not_reuse_prior_acceptance(attachment_site, tmp_path):
    base, _ = attachment_site
    src = await source(base, tmp_path / "source")
    out = tmp_path / "out"
    assert (await harvest_attachments(attachment_request(src), out))["accepted"]
    stopped = await harvest_attachments(attachment_request(src, max_seconds=0.1), out)
    assert not stopped["accepted"] and stopped["reason"] == "request_byte_or_time_budget_exhausted"
