"""Observable export submission, status polling, manifests and workflow handoffs."""

import asyncio
import hashlib
import json
import sqlite3
import time
from collections import Counter
from pathlib import Path

import httpx
import pytest
from filelock import FileLock

from magic_scraper.acquisition import acquire_site
from magic_scraper.acquisition_spec import AcquisitionRequest
from magic_scraper.export_spec import ExportRequest
from magic_scraper.exports import harvest_export
from magic_scraper.request_templates import save_request

BASE = "https://publisher.test"
DATA = b"id,value\n1,alpha\n2,beta\n"


class Payload(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield DATA


def binary():
    return httpx.Response(
        200, stream=Payload(), headers={"content-type": "text/csv", "content-length": str(len(DATA))}
    )


def request(**kw):
    recipe = kw.pop("recipe", {})
    return ExportRequest(
        **{
            "recipe": {"url": BASE + "/status/1", **recipe},
            "respect_robots": False,
            "allow_private": True,
            "delay": 0,
            "poll_interval": 0,
            **kw,
        }
    )


def complete(**kw):
    return {
        "id": "1",
        "status": "ready",
        "files": [{"url": BASE + "/file.csv", "size": len(DATA), "sha256": hashlib.sha256(DATA).hexdigest()}],
        **kw,
    }


def rows(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines()]


async def test_get_202_location_resume_files_and_zero_network_reuse(tmp_path):
    hits = Counter()

    def handler(r):
        hits[r.url.path] += 1
        if r.url.path == "/begin":
            return httpx.Response(202, headers={"location": "/status/1"})
        return binary() if r.url.path == "/file.csv" else httpx.Response(200, json=complete())

    req = request(recipe={"url": BASE + "/begin"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first = await harvest_export(req, tmp_path, client=client)
        assert first["phase"] == "polling" and first["status_url"] == BASE + "/status/1"
        done = await harvest_export(req, tmp_path, client=client)
        assert done["accepted"] and done["files_acquired"]
        assert Path(rows(tmp_path / "downloads/files.jsonl")[0]["file"]).read_bytes() == DATA
        before = {p.name: p.read_bytes() for p in tmp_path.glob("*.jsonl")}
        reused = await harvest_export(req, tmp_path, client=client)
        assert reused["accepted"] and reused["requests_this_run"] == 0
        assert all((tmp_path / p).read_bytes() == b for p, b in before.items())
    assert hits == {"/begin": 1, "/status/1": 1, "/file.csv": 1}


async def test_retry_after_is_persisted_without_waiting_or_requesting(tmp_path):
    hits = 0

    def handler(r):
        nonlocal hits
        hits += 1
        return httpx.Response(202, json={"id": "1", "status": "running"}, headers={"retry-after": "120"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first = await harvest_export(request(), tmp_path, client=client)
        second = await harvest_export(request(), tmp_path, client=client)
    assert first["next_poll_at"] > time.time() + 115
    assert hits == 1 and second["requests_this_run"] == second["polls_this_run"] == 0


def submitting(tmp_path, *, idempotent=False):
    directory = tmp_path / "templates"
    ref = save_request(BASE + "/exports", "POST", {"operation": "export", "format": "csv"}, directory)
    return request(
        recipe={
            "url": BASE + "/exports",
            "submission": {
                "purpose": "read_export",
                "request_ref": ref,
                "idempotency_header": "Idempotency-Key" if idempotent else "",
            },
        },
        requests_dir=str(directory),
    )


async def test_uncertain_post_never_repeats_and_can_attach_existing_job(tmp_path):
    req, out, hits = submitting(tmp_path), tmp_path / "out", Counter()

    def handler(r):
        hits[r.method + " " + r.url.path] += 1
        if r.method == "POST":
            raise httpx.ReadTimeout("response lost")
        return binary() if r.url.path == "/file.csv" else httpx.Response(200, json=complete())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        uncertain = await harvest_export(req, out, client=client)
        assert uncertain["phase"] == "submission_uncertain" and uncertain["submission_attempts"] == 1
        again = await harvest_export(req.model_copy(update={"retry_failed": True}), out, client=client)
        assert again["requests_this_run"] == 0 and hits["POST /exports"] == 1
        attached = await harvest_export(
            req.model_copy(update={"attach_status_url": BASE + "/status/1"}), out, client=client
        )
        assert attached["accepted"] and attached["submission_attempts"] == 1


async def test_declared_idempotency_reuses_same_key_after_lost_response(tmp_path):
    req, out, keys, external_jobs = submitting(tmp_path, idempotent=True), tmp_path / "out", [], set()

    def handler(r):
        if r.method == "POST":
            key = r.headers["idempotency-key"]
            keys.append(key)
            external_jobs.add(key)
            if len(keys) == 1:
                raise httpx.ReadTimeout("response lost after job creation")
            return httpx.Response(202, json={"id": "1", "status": "queued", "status_url": BASE + "/status/1"})
        return binary() if r.url.path == "/file.csv" else httpx.Response(200, json=complete())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await harvest_export(req, out, client=client)
        final = await harvest_export(req, out, client=client)
    assert final["accepted"] and len(keys) == 2 and len(external_jobs) == 1


async def test_cancellation_after_submission_intent_does_not_resubmit(tmp_path):
    req, out, hits = submitting(tmp_path), tmp_path / "out", 0

    async def handler(r):
        nonlocal hits
        hits += 1
        raise asyncio.CancelledError()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(asyncio.CancelledError):
            await harvest_export(req, out, client=client)
        result = await harvest_export(req, out, client=client)
    assert result["phase"] == "submission_uncertain" and hits == 1


async def test_idempotent_submission_respects_retry_after(tmp_path):
    req, out, hits = submitting(tmp_path, idempotent=True), tmp_path / "out", 0

    def handler(r):
        nonlocal hits
        hits += 1
        return httpx.Response(429, headers={"retry-after": "120"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await harvest_export(req, out, client=client)
        reused = await harvest_export(req, out, client=client)
    assert hits == 1 and reused["requests_this_run"] == 0


async def test_partial_server_results_are_preserved_without_complete_claim(tmp_path):
    def handler(r):
        return (
            binary()
            if r.url.path == "/file.csv"
            else httpx.Response(
                200, json={"id": "1", "status": "failed", "partial_files": [BASE + "/file.csv"]}
            )
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await harvest_export(request(), tmp_path, client=client)
        reused = await harvest_export(request(), tmp_path, client=client)
    assert result["files_acquired"] and result["manifest_ready"]
    assert not result["accepted"] and not result["source_complete"] and result["source_state"] == "failed"
    assert reused["requests_this_run"] == 0 and not reused["accepted"]


@pytest.mark.parametrize("allow_empty", [False, True])
async def test_empty_exports_need_explicit_contract(tmp_path, allow_empty):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=complete(files=[])))
    ) as client:
        result = await harvest_export(
            request(recipe={"empty_is_valid": allow_empty}), tmp_path, client=client
        )
    assert result["accepted"] is allow_empty


@pytest.mark.parametrize("change", ["identity", "state", "location"])
async def test_changed_or_unknown_job_evidence_is_not_followed(tmp_path, change):
    hits = 0

    def handler(r):
        nonlocal hits
        hits += 1
        if hits == 1:
            return httpx.Response(200, json={"id": "1", "status": "running"})
        data = complete()
        if change == "identity":
            data["id"] = "other"
        elif change == "state":
            data["status"] = "surprising"
        else:
            data["status_url"] = BASE + "/other"
        return httpx.Response(200, json=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await harvest_export(request(), tmp_path, client=client)
        result = await harvest_export(request(), tmp_path, client=client)
        reused = await harvest_export(request(), tmp_path, client=client)
    assert result["phase"] == "needs_attention" and result["polls"] == 2
    assert hits == 2 and reused["requests_this_run"] == 0


async def test_result_url_scope_is_checked_before_download(tmp_path):
    hits = []

    def handler(r):
        hits.append(str(r.url))
        return httpx.Response(200, json=complete(files=["https://outside.test/file.csv"]))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await harvest_export(request(), tmp_path, client=client)
    assert result["phase"] == "needs_attention" and hits == [BASE + "/status/1"]


@pytest.mark.parametrize("damage", ["state", "events", "files", "payload", "contract"])
async def test_checkpoint_and_payload_corruption_rejected(tmp_path, damage):
    def handler(r):
        return binary() if r.url.path == "/file.csv" else httpx.Response(200, json=complete())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await harvest_export(request(), tmp_path, client=client)
        assert result["accepted"]
    if damage == "payload":
        Path(rows(tmp_path / "downloads/files.jsonl")[0]["file"]).write_bytes(b"broken")
    else:
        with sqlite3.connect(tmp_path / "export.sqlite3") as db:
            if damage == "state":
                db.execute("UPDATE meta SET value='{}' WHERE key='state'")
            elif damage == "contract":
                db.execute("DELETE FROM meta WHERE key='contract'")
            else:
                db.execute("DELETE FROM " + damage)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: pytest.fail("Unexpected request"))
    ) as client:
        with pytest.raises(ValueError, match="integrity|inventory|checksum|verification"):
            await harvest_export(request(), tmp_path, client=client)


async def test_global_request_budget_resumes_downloads_without_repolling(tmp_path):
    hits = Counter()

    def handler(r):
        hits[r.url.path] += 1
        return binary() if r.url.path == "/file.csv" else httpx.Response(200, json=complete())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first = await harvest_export(request(max_requests=1), tmp_path, client=client)
        assert first["manifest_ready"] and not first["files_acquired"]
        second = await harvest_export(request(max_requests=1), tmp_path, client=client)
    assert second["accepted"] and hits["/status/1"] == hits["/file.csv"] == 1


async def test_lock_and_contract_changes_rejected(tmp_path):
    def handler(r):
        return httpx.Response(200, json={"id": "1", "status": "running"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await harvest_export(request(), tmp_path, client=client)
        with pytest.raises(ValueError, match="changed"):
            await harvest_export(request(recipe={"status_path": "/state"}), tmp_path, client=client)
        with FileLock(tmp_path / "export.lock"):
            with pytest.raises(ValueError, match="locked"):
                await harvest_export(request(), tmp_path, client=client)


@pytest.mark.parametrize("partial", [False, True])
async def test_hf_conversion_manifest_pins_commit_and_preserves_partial_scope(tmp_path, partial):
    commit, hits = "a" * 40, []

    def handler(r):
        hits.append(str(r.url))
        if r.url.path == "/parquet":
            return httpx.Response(
                200,
                json={
                    "parquet_files": [
                        {
                            "dataset": "owner/demo",
                            "config": "default",
                            "split": "train",
                            "filename": "0000.parquet",
                            "size": len(DATA),
                            "url": "https://hub.test/datasets/owner/demo/resolve/refs%2Fconvert%2Fparquet/default/train/0000.parquet",
                        }
                    ],
                    "pending": [],
                    "failed": [],
                    "partial": partial,
                },
            )
        if r.url.path.startswith("/api/datasets/"):
            return httpx.Response(200, json={"sha": commit})
        assert commit in r.url.path
        return binary()

    req = request(
        recipe={
            "url": BASE + "/parquet?dataset=owner/demo",
            "adapter": "huggingface_parquet",
            "hf_hub_url": "https://hub.test",
        },
        allowed_hosts=["hub.test"],
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await harvest_export(req, tmp_path, client=client)
    assert result["files_acquired"] and result["accepted"] is not partial
    assert result["snapshot"]["commit"] == commit and len(hits) == 3
    assert rows(result["artifacts"]["files"]["path"])[0]["provenance"]["split"] == "train"


async def test_http_202_automatically_enters_acquisition_pipeline(tmp_path):
    hits = Counter()

    def handler(r):
        hits[r.url.path] += 1
        if r.url.path == "/":
            return httpx.Response(
                200, text='<a href="/begin">Export</a>', headers={"content-type": "text/html"}
            )
        if r.url.path == "/begin":
            return httpx.Response(202, headers={"content-type": "application/json", "location": "/status/1"})
        if r.url.path == "/status/1":
            return httpx.Response(200, json=complete())
        return binary()

    req = AcquisitionRequest(
        discovery={
            "url": BASE + "/",
            "respect_robots": False,
            "allow_private": True,
            "delay": 0,
            "conventional_documents": False,
        },
        downloads={"delay": 0},
        export_options={"delay": 0, "poll_interval": 0},
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await acquire_site(req, tmp_path, client=client)
        assert result["pipeline_exhausted"], rows(tmp_path / "jobs.jsonl")
        again = await acquire_site(req, tmp_path, client=client)
    assert again["requests_this_run"] == 0
    assert {j["kind"] for j in rows(tmp_path / "jobs.jsonl")} == {"discovery", "export", "file"}
    assert hits == {"/": 1, "/begin": 1, "/status/1": 1, "/file.csv": 1}


@pytest.mark.parametrize(
    "data",
    [
        {"id": "1", "status": "running", "status_url": {"url": "bad"}},
        {"id": {"bad": "id"}, "status": "ready", "files": []},
        {"id": "1", "status": "ready", "files": {"url": BASE + "/file.csv"}},
    ],
)
async def test_malformed_status_contract_returns_inspectable_failure(tmp_path, data):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=data))
    ) as client:
        result = await harvest_export(request(), tmp_path, client=client)
    assert result["phase"] == "needs_attention" and not result["accepted"]


async def test_hf_metadata_request_budget_can_resume(tmp_path):
    hits = Counter()

    def handler(r):
        hits[r.url.path] += 1
        if r.url.path == "/parquet":
            return httpx.Response(
                200,
                json={
                    "parquet_files": [
                        {
                            "dataset": "owner/demo",
                            "config": "default",
                            "split": "train",
                            "filename": "part.parquet",
                            "size": len(DATA),
                            "url": "https://hub.test/datasets/owner/demo/resolve/refs%2Fconvert%2Fparquet/default/train/part.parquet",
                        }
                    ],
                    "pending": [],
                    "failed": [],
                    "partial": False,
                },
            )
        if r.url.path.startswith("/api/"):
            return httpx.Response(200, json={"sha": "a" * 40})
        return binary()

    req = request(
        recipe={
            "url": BASE + "/parquet?dataset=owner/demo",
            "adapter": "huggingface_parquet",
            "hf_hub_url": "https://hub.test",
        },
        allowed_hosts=["hub.test"],
        max_requests=1,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first = await harvest_export(req, tmp_path, client=client)
        assert first["phase"] == "polling" and first["requests_this_run"] == 1
        second = await harvest_export(req.model_copy(update={"max_requests": 10}), tmp_path, client=client)
    assert second["accepted"]


async def test_signed_values_remain_private_and_replayable(tmp_path):
    secret = "fixture-value-only"
    seen = []

    def handler(r):
        seen.append(str(r.url))
        return (
            binary()
            if r.url.path == "/file.csv"
            else httpx.Response(200, json=complete(files=[BASE + "/file.csv?token=" + secret]))
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await harvest_export(request(), tmp_path, client=client)
    assert result["accepted"] and any(secret in u for u in seen)
    for name in ("export-report.json", "export-files.jsonl", "events.jsonl"):
        assert secret not in (tmp_path / name).read_text()
    assert secret in (tmp_path / "manifest.private.jsonl").read_text()
    assert (tmp_path / "manifest.private.jsonl").stat().st_mode & 0o077 == 0


async def test_manifest_capacity_stop_rolls_back_and_explicit_retry_recovers(tmp_path):
    items = [{"url": BASE + f"/part/{i}.csv"} for i in range(5)]

    def handler(r):
        return httpx.Response(200, json=complete(files=items)) if r.url.path == "/status/1" else binary()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first = await harvest_export(request(max_items=2), tmp_path, client=client)
        assert first["phase"] == "needs_attention" and first["files"] == 0
        final = await harvest_export(request(retry_failed=True), tmp_path, client=client)
    assert final["accepted"] and final["files"] == 5


async def test_graphql_mutation_is_not_an_export_submission(tmp_path):
    directory = tmp_path / "templates"
    ref = save_request(
        BASE + "/graphql", "POST", {"query": "mutation { deleteUser(id: 1) { id } }"}, directory
    )
    req = request(
        recipe={"url": BASE + "/graphql", "submission": {"purpose": "read_export", "request_ref": ref}},
        requests_dir=str(directory),
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: pytest.fail("Mutation was sent"))
    ) as client:
        with pytest.raises(ValueError, match="mutation|query|read"):
            await harvest_export(req, tmp_path / "out", client=client)


async def test_poll_failure_limit_can_be_repaired_without_resubmission(tmp_path):
    responses = iter([500, 500, 200])

    def handler(r):
        status = next(responses)
        return httpx.Response(status, json=complete() if status == 200 else {})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first = await harvest_export(request(max_poll_failures=2), tmp_path, client=client)
        second = await harvest_export(request(max_poll_failures=2), tmp_path, client=client)
        assert first["phase"] == "polling" and second["reason"] == "poll_failure_limit"
        stopped = await harvest_export(request(max_poll_failures=2), tmp_path, client=client)
        assert stopped["requests_this_run"] == 0
        repaired = await harvest_export(
            request(max_poll_failures=2, retry_failed=True, download_files=False), tmp_path, client=client
        )
    assert repaired["accepted"] and repaired["submission_attempts"] == 0


async def test_budget_stop_does_not_consume_unmade_polls(tmp_path):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"status": "running"}))
    ) as client:
        result = await harvest_export(request(max_requests=1, max_polls_per_run=10), tmp_path, client=client)
    assert result["polls"] == result["requests_this_run"] == 1


def test_event_and_manifest_share_one_metadata_budget(tmp_path):
    from magic_scraper.export_store import ExportStore

    store = ExportStore(tmp_path, request(max_metadata_bytes=1024))
    state = {"events": 0, "event_hash": "", "metadata_bytes": 600, "file_metadata_bytes": 400}
    try:
        with pytest.raises(ValueError, match="metadata byte limit"), store.db:
            store.save(state, {"response": "x" * 50})
        assert store.db.execute("SELECT count(*) FROM events").fetchone()[0] == 0
    finally:
        store.close()
