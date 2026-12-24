"""End-to-end handoffs, interruption, provenance and integrity for acquisition workflows."""

import asyncio
import json
import sqlite3
from collections import Counter
from pathlib import Path

import httpx
import pytest
from filelock import FileLock

from magic_scraper.acquisition import Acquisition, acquire_site
from magic_scraper.acquisition_spec import AcquisitionRequest
from magic_scraper.frontier_spec import FrontierRequest

BASE = "https://publisher.test"


class Payload(httpx.AsyncByteStream):
    def __init__(self, data):
        self.data = data

    async def __aiter__(self):
        yield self.data


def binary(data, content_type):
    return httpx.Response(
        200, stream=Payload(data), headers={"content-type": content_type, "content-length": str(len(data))}
    )


def request(**kw):
    discovery = kw.pop("discovery", {})
    return AcquisitionRequest(
        discovery=FrontierRequest(
            **{
                "url": BASE + "/",
                "respect_robots": False,
                "allow_private": True,
                "delay": 0,
                "conventional_documents": False,
                "recover_links": False,
                **discovery,
            }
        ),
        **{
            "downloads": {"delay": 0},
            "harvest": {"delay": 0},
            "documents": {"ocr": "never", "tables": "off"},
            **kw,
        },
    )


def html(body):
    return httpx.Response(200, text=body, headers={"content-type": "text/html"})


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def jobs(path, kind):
    return [j for j in rows(path / "jobs.jsonl") if j["kind"] == kind]


async def finish(req, out, client, runs=30):
    for _ in range(runs):
        result = await acquire_site(req, out, client=client)
        if result["pipeline_exhausted"]:
            return result
    pytest.fail("Pipeline did not drain: " + json.dumps(result))


async def test_api_filters_pagination_record_links_and_zero_network_reuse(tmp_path):
    hits = Counter()

    def handler(r):
        hits[str(r.url)] += 1
        if r.url.path == "/":
            return html(
                '<script>fetch("/api/items?country=US&page=1");fetch("/api/items?country=US&page=2");fetch("/api/items?country=CA&page=1")</script>'
            )
        if r.url.path == "/api/items":
            page = int(r.url.params["page"])
            return httpx.Response(
                200,
                json={
                    "items": [{"id": r.url.params["country"] + str(page), "url": BASE + "/detail"}],
                    "has_next": page < 2,
                },
            )
        if r.url.path == "/detail":
            return html('<a href="/">Home</a>')
        return httpx.Response(404)

    req = request(max_stages_per_run=1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await finish(req, tmp_path, client)
        collections = jobs(tmp_path, "api")
        assert len(collections) == 2
        assert sorted(j["result"]["records"] for j in collections) == [2, 2]
        actual = [row for j in collections for row in rows(Path(j["artifacts"]["dataset"]["path"]))]
        assert {r["id"] for r in actual} == {"US1", "US2", "CA1", "CA2"}
        assert result["delivered_links"] == 4
        assert hits[BASE + "/detail"] == 1
        original = dict(hits)
        final = await acquire_site(req, tmp_path, client=client)
        assert final["requests_this_run"] == 0 and final["stages_this_run"] == 0
        assert final["pipeline_exhausted"] and not final["whole_site_complete"]
        assert dict(hits) == original


async def test_pdf_link_to_page_to_api_without_manual_handoffs(tmp_path):
    import pymupdf

    doc = pymupdf.open()
    for _ in range(2):
        page = doc.new_page()
        page.insert_text((70, 70), "The publisher data portal contains the annual public record collection.")
        page.insert_link(
            {"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(65, 50, 250, 80), "uri": BASE + "/portal"}
        )
    data = doc.tobytes()
    doc.close()
    hits = Counter()

    def handler(r):
        hits[r.url.path] += 1
        if r.url.path == "/":
            return html('<a href="/guide.pdf">Guide</a>')
        if r.url.path == "/guide.pdf":
            return binary(data, "application/pdf")
        if r.url.path == "/portal":
            return html('<script>fetch("/api/data")</script>')
        if r.url.path == "/api/data":
            return httpx.Response(200, json={"items": [{"id": i} for i in range(7)], "has_next": False})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        final = await finish(request(), tmp_path, client)
    assert final["pipeline_exhausted"]
    assert {j["kind"] for j in rows(tmp_path / "jobs.jsonl")} == {"discovery", "file", "pdf", "api"}
    assert jobs(tmp_path, "api")[0]["result"]["records"] == 7
    assert final["delivered_links"] == 2
    assert hits["/guide.pdf"] == hits["/portal"] == 1
    associations = rows(tmp_path / "discovery/associations.jsonl")
    assert len([a for a in associations if a["item"]["url"] == BASE + "/portal"]) == 2


async def test_parquet_links_reenter_discovery(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq

    sink = pa.BufferOutputStream()
    pq.write_table(pa.table({"id": [1, 2], "url": [BASE + "/one", BASE + "/two"]}), sink)
    payload = sink.getvalue().to_pybytes()
    hits = Counter()

    def handler(r):
        hits[r.url.path] += 1
        if r.url.path == "/":
            return html('<a href="/data.parquet">Records</a>')
        if r.url.path == "/data.parquet":
            return binary(payload, "application/vnd.apache.parquet")
        return html("Detail")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        final = await finish(request(), tmp_path, client)
    assert jobs(tmp_path, "parquet")[0]["result"]["rows"] == 2
    assert final["delivered_links"] == 2
    assert hits["/one"] == hits["/two"] == hits["/data.parquet"] == 1


async def test_child_completed_before_parent_commit_resumes_without_redownload(tmp_path, monkeypatch):
    hits = Counter()

    def handler(r):
        hits[r.url.path] += 1
        return html('<a href="/data.csv">Data</a>') if r.url.path == "/" else binary(b"id\n1\n", "text/csv")

    original = Acquisition.capture_result
    interrupted = False

    def crash(self, job, result):
        nonlocal interrupted
        if job["kind"] == "file" and not interrupted:
            interrupted = True
            raise asyncio.CancelledError()
        return original(self, job, result)

    monkeypatch.setattr(Acquisition, "capture_result", crash)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(asyncio.CancelledError):
            await acquire_site(request(), tmp_path, client=client)
        final = await finish(request(), tmp_path, client)
    assert final["pipeline_exhausted"]
    assert hits["/data.csv"] == 1


@pytest.mark.parametrize("damage", ["snapshot", "payload", "entry", "deletion", "status"])
async def test_tampering_rejected_before_any_network(tmp_path, damage):
    def handler(r):
        return html('<a href="/data.csv">Data</a>') if r.url.path == "/" else binary(b"id\n1\n", "text/csv")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await finish(request(), tmp_path, client)
    if damage == "snapshot":
        next((tmp_path / "snapshots").iterdir()).write_text("damaged")
    elif damage == "payload":
        next((tmp_path / "jobs").glob("*/files/*.bin")).write_bytes(b"broken")
    else:
        with sqlite3.connect(tmp_path / "acquisition.sqlite3") as db:
            if damage == "entry":
                db.execute("UPDATE entries SET body='{}' WHERE kind='job'")
            elif damage == "status":
                db.execute("UPDATE entries SET status='complete' WHERE kind='handoff'")
                db.execute("UPDATE entries SET status='pending' WHERE kind='job'")
            else:
                db.execute("DELETE FROM entries WHERE kind='job'")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: pytest.fail("Unexpected network"))
    ) as client:
        with pytest.raises(ValueError, match="integrity|inventory"):
            await acquire_site(request(), tmp_path, client=client)


async def test_scope_change_and_lock_rejected(tmp_path):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: html("Root"))) as client:
        await finish(request(), tmp_path, client)
        with pytest.raises(ValueError, match="scope"):
            await acquire_site(request(discovery={"allowed_hosts": ["extra.test"]}), tmp_path, client=client)
        with FileLock(tmp_path / "acquisition.lock"):
            with pytest.raises(ValueError, match="locked"):
                await acquire_site(request(), tmp_path, client=client)


async def test_import_snapshot_survives_external_report_change(tmp_path):
    imported, out = tmp_path / "input.jsonl", tmp_path / "out"
    imported.write_text(json.dumps({"url": BASE + "/old"}) + "\n")
    req = request(discovery={"imports": [{"path": str(imported), "kind": "resources"}]})
    hits = Counter()

    def handler(r):
        hits[r.url.path] += 1
        return html("Root")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await finish(req, out, client)
        imported.write_text(json.dumps({"url": BASE + "/new"}) + "\n")
        reused = await acquire_site(req, out, client=client)
    assert reused["requests_this_run"] == 0 and hits["/old"] == 1 and hits["/new"] == 0


def test_conflicting_child_scope_is_rejected():
    with pytest.raises(ValueError, match="scope is shared"):
        request(harvest={"allowed_hosts": ["extra.test"]})


@pytest.mark.parametrize(
    "bound,value",
    [
        ("max_jobs", 1),
        ("max_links_per_stage", 1),
        ("max_checkpoint_bytes", 6000),
        ("max_snapshot_total_bytes", 1200),
    ],
)
async def test_capacity_rollback_can_resume_without_losing_work(tmp_path, bound, value):
    def handler(r):
        if r.url.path == "/":
            return html('<script>fetch("/api/items")</script>')
        if r.url.path == "/api/items":
            return httpx.Response(
                200,
                json={"items": [{"id": i, "url": BASE + "/p" + str(i)} for i in range(3)], "has_next": False},
            )
        return html("Detail")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        stopped = await acquire_site(request(**{bound: value}), tmp_path, client=client)
        assert not stopped["pipeline_exhausted"] and "limit" in stopped["reason"]
        final = await finish(request(), tmp_path, client)
    assert final["delivered_links"] == 3
    assert jobs(tmp_path, "api")[0]["result"]["records"] == 3


async def test_append_new_file_preserves_completed_transfer_and_all_references(tmp_path):
    hits = Counter()

    def handler(r):
        hits[r.url.path] += 1
        if r.url.path == "/":
            return html('<a href="/same.csv">File</a>')
        if r.url.path == "/added":
            return html('<a href="/same.csv">Same</a><a href="/new.csv">New</a>')
        return binary(b"id\n1\n", "text/csv")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await finish(request(), tmp_path, client)
        result = await finish(request(discovery={"resources": [{"url": BASE + "/added"}]}), tmp_path, client)
    assert result["pipeline_exhausted"] and len(jobs(tmp_path, "file")) == 2
    assert hits["/same.csv"] == hits["/new.csv"] == 1
    refs = [
        x for x in rows(tmp_path / "discovery/associations.jsonl") if x["item"]["url"] == BASE + "/same.csv"
    ]
    assert len(refs) == 2


async def test_partial_collection_delivers_each_record_link_once(tmp_path):
    def handler(r):
        if r.url.path == "/":
            return html('<script>fetch("/api/items?page=1")</script>')
        if r.url.path == "/api/items":
            page = int(r.url.params["page"])
            return httpx.Response(
                200, json={"items": [{"id": page, "url": BASE + "/same"}], "has_next": page < 4}
            )
        return html("Detail")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await finish(request(harvest={"delay": 0, "max_pages": 1}), tmp_path, client)
    assert result["delivered_links"] == 4
    assert jobs(tmp_path, "api")[0]["result"]["records"] == 4
    assert (
        len(
            [x for x in rows(tmp_path / "discovery/associations.jsonl") if x["item"]["url"] == BASE + "/same"]
        )
        == 4
    )


async def test_request_budget_shared_across_stages(tmp_path):
    hits = Counter()

    def handler(r):
        hits[r.url.path] += 1
        if r.url.path == "/":
            return html('<script>fetch("/api/items?page=1")</script><a href="/file.csv">File</a>')
        if r.url.path == "/file.csv":
            return binary(b"id\n1\n", "text/csv")
        return httpx.Response(200, json={"items": [{"id": 1}], "has_next": False})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        stopped = await acquire_site(request(max_requests=2), tmp_path, client=client)
        assert stopped["requests_this_run"] <= 2 and not stopped["pipeline_exhausted"]
        assert sum(hits.values()) <= 2
        final = await finish(request(), tmp_path, client)
    assert final["pipeline_exhausted"]


async def test_shared_challenge_blocks_new_download_requests(tmp_path):
    hits = Counter()

    def handler(r):
        hits[r.url.path] += 1
        if r.url.path == "/":
            return html('<a href="/file.csv">File</a><script>fetch("/api/items")</script>')
        if r.url.path == "/api/items":
            return html("<html>Verify you are human</html>")
        pytest.fail("Blocked origin should not receive a file request")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first = await acquire_site(request(), tmp_path, client=client)
        second = await acquire_site(request(), tmp_path, client=client)
    assert not first["pipeline_exhausted"] and second["requests_this_run"] == 0
    assert hits["/file.csv"] == 0
    assert jobs(tmp_path, "file")[0]["result"]["reason"] == "shared_access:challenge"


async def test_private_query_values_replayed_but_not_exported(tmp_path):
    secret = "local-test-value-not-a-credential"
    hits = []

    def handler(r):
        hits.append(str(r.url))
        if r.url.path == "/":
            return html('<script>fetch("/api/items?token=' + secret + '")</script>')
        assert r.url.params["token"] == secret
        return httpx.Response(200, json={"items": [{"id": 1}], "has_next": False})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await finish(request(), tmp_path, client)
    assert len([u for u in hits if secret in u]) == 2
    for name in ("jobs.jsonl", "associations.jsonl", "acquisition-report.json"):
        assert secret not in (tmp_path / name).read_text()


async def test_failed_discovery_import_does_not_spin_or_retry_without_request(tmp_path):
    imported, out = tmp_path / "bad.jsonl", tmp_path / "out"
    imported.write_text("not json\n")
    req = request(discovery={"imports": [{"path": str(imported), "kind": "resources"}]})
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: pytest.fail("Unexpected request"))
    ) as client:
        first = await acquire_site(req, out, client=client)
        second = await acquire_site(req, out, client=client)
    assert first["stages_this_run"] == 1
    assert second["stages_this_run"] == 0 and second["states"] == {"failed": 1}
