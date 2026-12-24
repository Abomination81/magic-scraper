"""Observed catalog -> pinned Hub files -> exact rows/images, with durable lineage."""

import asyncio
import hashlib
import json
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest

import test_hub as fixtures
from test_hub_access import prep
from magic_scraper.acquisition import Acquisition, acquire_site
from magic_scraper.acquisition_spec import AcquisitionRequest
from magic_scraper.hub_urls import repository_link
from magic_scraper.sessions import prepare_session, ProfileLease

hub_site = fixtures.hub_site


def rows(path):
    return fixtures.records(Path(path))


def jobs(out, kind):
    return [j for j in rows(out / "jobs.jsonl") if j["kind"] == kind]


def add_file(state, path, data):
    state["payloads"][path] = data
    state["entries"].append(
        {
            "type": "file",
            "path": path,
            "size": len(data),
            "oid": fixtures.git_hash(b"pointer"),
            "lfs": {"oid": hashlib.sha256(data).hexdigest(), "size": len(data), "pointerSize": 100},
        }
    )


def catalog(base, state, count=12):
    import pyarrow as pa
    import pyarrow.parquet as pq

    expected = []
    for part in range(2):
        values = [{"id": part * count + n, "image": bytes([n % 256]) * (n + 1)} for n in range(count)]
        sink = pa.BufferOutputStream()
        pq.write_table(pa.Table.from_pylist(values), sink, row_group_size=4)
        add_file(state, f"data/part-{part}.parquet", sink.getvalue().to_pybytes())
        expected.extend(values)
    state["catalog"] = (
        "<html><body>"
        + "".join(
            f'<a href="{base}/datasets/org/demo{suffix}">Dataset</a>'
            for suffix in (
                "",
                "/tree/main",
                "/blob/main/data/part-0.parquet",
                "/resolve/main/data/part-1.parquet?download=true",
            )
        )
        + "</body></html>"
    )
    return expected


def request(base, state, **kw):
    discovery = kw.pop("discovery", {})
    hub = kw.pop("hub", {})
    downloads = kw.pop("downloads", {})
    return AcquisitionRequest(
        discovery=dict(
            url=base + "/catalog",
            allow_private=True,
            respect_robots=False,
            delay=0,
            recover_links=False,
            conventional_documents=False,
            **discovery,
        ),
        hub={"origins": [base], "include": ["*.parquet"], "page_size": 2, **hub},
        downloads=dict(delay=0, anonymous_redirect_hosts=[urlsplit(state["cdn"]).netloc], **downloads),
        documents=dict(ocr="never", tables="off"),
        **{"follow_record_links": False, **kw},
    )


async def finish(req, out, runs=30):
    for _ in range(runs):
        result = await acquire_site(req, out)
        if result["pipeline_exhausted"]:
            return result
    pytest.fail("Pipeline did not drain: " + json.dumps(rows(out / "jobs.jsonl")))


@pytest.mark.parametrize(
    "suffix,revision,path",
    [
        ("/datasets/org/name", "main", ""),
        ("/datasets/org/name/tree/main", "main", ""),
        ("/datasets/org/name/resolve/a%2Fb/data/x.parquet?download=true", "a/b", "data/x.parquet"),
        ("/spaces/org/name/blob/main/app.py", "main", "app.py"),
        ("/org/name/tree/refs/pr/12/data", "refs/pr/12", "data"),
        ("/datasets/org/name/tree/refs/convert/parquet", "refs/convert/parquet", ""),
    ],
)
def test_observed_repository_link(suffix, revision, path):
    link = repository_link("https://huggingface.co" + suffix, ["https://huggingface.co"])
    assert (
        link
        and link["repo_id"] == "org/name"
        and link["revision"] == revision
        and link["observed_path"] == path
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://huggingface.co/blog/article",
        "https://huggingface.co/datasets",
        "https://huggingface.co/user",
        "https://huggingface.co/datasets/org/name/discussions/2",
        "https://evil.test/datasets/org/name",
        "https://huggingface.co/datasets/org/name?token=private",
        "https://huggingface.co/org/name/tree/refs/pr",
        "https://huggingface.co/datasets/org/name/resolve/main/../outside",
        "https://huggingface.co/datasets/org/name/resolve/main",
        "https://huggingface.co@evil.test/datasets/org/name",
    ],
)
def test_ambiguous_or_unrelated_routes_stay_links(url):
    assert repository_link(url, ["https://huggingface.co"]) is None


async def test_catalog_to_two_parquet_files_exact_rows_images_and_zero_reuse(hub_site, tmp_path):
    base, state = hub_site
    expected = catalog(base, state)
    req = request(base, state, max_stages_per_run=1)
    out = tmp_path / "out"
    result = await finish(req, out)
    assert result["pipeline_exhausted"] and not result["whole_site_complete"]
    assert len(jobs(out, "hub")) == len(jobs(out, "parquet")) == 1
    assert not jobs(out, "file")
    native = jobs(out, "hub")[0]
    associations = [a for a in rows(out / "associations.jsonl") if a["job"] == native["id"]]
    assert len(associations) == 4
    lineage = rows(out / "native-files.jsonl")
    assert len(lineage) == 2 and all(f["source"]["commit"] == fixtures.COMMIT for f in lineage)
    extraction = jobs(out, "parquet")[0]
    pack = Path(extraction["artifacts"]["binary_pack"]["path"]).read_bytes()
    actual = []
    for row in rows(extraction["artifacts"]["dataset"]["path"]):
        value = dict(row["record"])
        binary = value["image"]["$binary"]
        value["image"] = pack[binary["offset"] : binary["offset"] + binary["bytes"]]
        actual.append(value)
        assert row["_source"]["file"] in {f["file"] for f in lineage}
    assert sorted(actual, key=lambda r: r["id"]) == expected
    assert len(state["cdn_calls"]) == 2
    assert not any(
        p.startswith("/datasets/org/demo/tree") or p == "/datasets/org/demo" for p in state["calls"]
    )
    stable = {
        p.name: p.read_bytes()
        for p in [out / "jobs.jsonl", out / "associations.jsonl", out / "native-files.jsonl"]
    }
    before = len(state["calls"]), len(state["cdn_calls"])
    reused = await acquire_site(req, out)
    assert reused["requests_this_run"] == reused["stages_this_run"] == 0
    assert before == (len(state["calls"]), len(state["cdn_calls"]))
    assert all((out / name).read_bytes() == value for name, value in stable.items())


async def test_shared_request_budget_and_pinned_revision_survive_resume(hub_site, tmp_path):
    base, state = hub_site
    catalog(base, state)
    req = request(base, state, max_requests=4)
    before = len(state["calls"]) + len(state["cdn_calls"])
    result = await acquire_site(req, tmp_path)
    assert result["requests_this_run"] == len(state["calls"]) + len(state["cdn_calls"]) - before == 4
    assert not result["pipeline_exhausted"]
    state["head"] = "b" * 40
    final = await finish(req.model_copy(update={"max_requests": 100}), tmp_path)
    assert final["pipeline_exhausted"] and jobs(tmp_path, "hub")[0]["result"]["commit"] == fixtures.COMMIT


async def test_scoped_repair_and_anonymous_cdn_through_automatic_pipeline(hub_site, tmp_path):
    base, state = hub_site
    catalog(base, state)
    state["auth"] = True
    preparation = prep(base, tmp_path)
    await prepare_session(preparation)
    state["expire_phase"] = "file"
    req = request(
        base,
        state,
        discovery=dict(access_profile="hub", profiles_dir=str(tmp_path / "profiles")),
        hub=dict(session_repairs=[preparation]),
    )
    before = len(state["calls"]) + len(state["cdn_calls"])
    result = await finish(req, tmp_path / "out")
    native = jobs(tmp_path / "out", "hub")[0]
    private = json.loads((tmp_path / "out/jobs" / native["id"] / "report.json").read_text())
    assert private["session_repairs"][0]["status"] == "verified"
    assert result["requests_this_run"] == len(state["calls"]) + len(state["cdn_calls"]) - before
    assert all(not r["cookie"] and not r["authorization"] for r in state["cdn_calls"])


async def test_interrupted_hub_result_is_reused_before_handoffs_commit(hub_site, tmp_path, monkeypatch):
    base, state = hub_site
    catalog(base, state)
    original = Acquisition.capture_result
    interrupted = False

    def capture(self, job, result):
        nonlocal interrupted
        if job["kind"] == "hub" and not interrupted:
            interrupted = True
            raise asyncio.CancelledError()
        return original(self, job, result)

    monkeypatch.setattr(Acquisition, "capture_result", capture)
    req = request(base, state)
    with pytest.raises(asyncio.CancelledError):
        await acquire_site(req, tmp_path)
    before = len(state["cdn_calls"])
    final = await finish(req, tmp_path)
    assert final["pipeline_exhausted"] and len(state["cdn_calls"]) == before == 2
    assert len(jobs(tmp_path, "parquet")) == 1


async def test_scoped_retry_keeps_unrelated_gates_and_shared_cooldown(hub_site, tmp_path):
    base, state = hub_site
    catalog(base, state)
    preparation = prep(base, tmp_path)
    await prepare_session(preparation)
    lease = ProfileLease("hub", tmp_path / "profiles")
    try:
        lease.data["access"] = {
            base: {"retry_at": time.time() + 60, "operations": {"b" * 64: {"kind": "forbidden"}}}
        }
        lease.dirty = True
    finally:
        lease.close()
    req = request(
        base,
        state,
        retry_failed=True,
        discovery=dict(access_profile="hub", profiles_dir=str(tmp_path / "profiles")),
    )
    # Seed a native repository directly so discovery does not need HTTP through the cooldown.
    req.discovery.url = base + "/datasets/org/demo"
    before = len(state["calls"])
    result = await acquire_site(req, tmp_path / "out")
    native = jobs(tmp_path / "out", "hub")[0]
    assert not result["pipeline_exhausted"] and result["requests_this_run"] == 0
    assert len(state["calls"]) == before
    saved = native["result"]["access"]["origin_states"][base]
    assert saved["retry_at"] > time.time() and saved["operations"]["b" * 64]["kind"] == "forbidden"


def test_default_contracts_omit_new_native_policy():
    req = AcquisitionRequest(discovery={"url": "https://example.com"})
    assert "hub" not in req.model_dump() and "hub_origins" not in req.discovery.model_dump()


async def test_failed_native_validation_still_consumes_shared_request_budget(hub_site, tmp_path):
    base, state = hub_site
    state["mode"] = "invalid_json"
    req = request(base, state, max_requests=1)
    req.discovery.url = base + "/datasets/org/demo"
    req.discovery.seed_urls = [base + "/datasets/org/other"]
    result = await acquire_site(req, tmp_path)
    assert result["requests_this_run"] == len(state["calls"]) == 1
    assert result["reason"] == "request_or_byte_budget"
    assert result["states"] == {"complete": 1, "failed": 1, "pending": 1}
    assert result["body_bytes_received_this_run"] > 0


async def test_failed_file_receipt_after_repair_preserves_all_network_costs(hub_site, tmp_path, monkeypatch):
    import magic_scraper.file_batch as module

    base, state = hub_site
    catalog(base, state)
    state["auth"] = True
    preparation = prep(base, tmp_path)
    await prepare_session(preparation)
    state["expire_phase"] = "file"
    req = request(
        base,
        state,
        discovery=dict(access_profile="hub", profiles_dir=str(tmp_path / "profiles")),
        hub=dict(session_repairs=[preparation]),
    )
    original = module.atomic_write

    def fail_receipt(path, raw):
        if Path(path).name == "report.json" and json.loads(raw).get("accepted"):
            raise OSError("Fixture failed to persist completed queue receipt")
        return original(path, raw)

    monkeypatch.setattr(module, "atomic_write", fail_receipt)
    before = len(state["calls"]) + len(state["cdn_calls"])
    out = tmp_path / "out"
    result = await acquire_site(req, out)
    assert result["states"] == {"complete": 1, "failed": 1}
    assert result["requests_this_run"] == len(state["calls"]) + len(state["cdn_calls"]) - before
    assert result["body_bytes_received_this_run"] > sum(
        len(state["payloads"][f"data/part-{i}.parquet"]) for i in range(2)
    )
    native = jobs(out, "hub")[0]
    history = json.loads((out / "jobs" / native["id"] / "hub-session-repair.json").read_text())
    assert history["attempts"][0]["status"] == "verified"
    monkeypatch.setattr(module, "atomic_write", original)
    transfers = len(state["cdn_calls"])
    final = await finish(req.model_copy(update={"retry_failed": True}), out)
    assert final["pipeline_exhausted"] and len(state["cdn_calls"]) == transfers


async def test_mixed_repository_pdf_links_feed_discovery_without_duplicate_extraction(hub_site, tmp_path):
    import pymupdf

    base, state = hub_site
    catalog(base, state)
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text(
            (50, 60), "The repository guide links back to the publisher's complete original catalog."
        )
        page.insert_link(
            {"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(50, 45, 400, 70), "uri": base + "/catalog"}
        )
        add_file(state, "data/guide.pdf", pdf.tobytes())
    req = request(base, state, hub={"include": ["*.pdf", "*.parquet"]}, follow_record_links=True)
    result = await finish(req, tmp_path)
    assert result["delivered_links"] == 1
    assert len(jobs(tmp_path, "pdf")) == len(jobs(tmp_path, "parquet")) == len(jobs(tmp_path, "hub")) == 1
    assert jobs(tmp_path, "parquet")[0]["result"]["rows"] == 24
    assert len(state["cdn_calls"]) == 3 and state["calls"].count("/catalog") == 1
    assert len(rows(tmp_path / "native-files.jsonl")) == 3


async def test_partial_bytes_resume_without_duplicate_file_transfer(hub_site, tmp_path):
    base, state = hub_site
    catalog(base, state)
    req = request(base, state, hub={"include": ["data/one.bin"]}, max_total_bytes=15_000)
    result = await acquire_site(req, tmp_path)
    native = jobs(tmp_path, "hub")[0]["result"]
    assert not result["pipeline_exhausted"]
    assert result["body_bytes_received_this_run"] >= native["response_bytes_this_run"] > 15_000
    result = await finish(req.model_copy(update={"max_total_bytes": 1_000_000}), tmp_path)
    assert result["pipeline_exhausted"] and any(c["range"] for c in state["cdn_calls"])
    source = rows(tmp_path / "native-files.jsonl")[0]
    assert Path(source["payload"]["path"]).read_bytes() == state["payloads"]["data/one.bin"]


async def test_recognition_origin_does_not_grant_network_scope(hub_site, tmp_path):
    base, state = hub_site
    catalog(base, state)
    req = request(base, state)
    req.discovery.url = req.discovery.url.replace("127.0.0.1", "localhost")
    result = await acquire_site(req, tmp_path)
    assert result["pipeline_exhausted"] and not jobs(tmp_path, "hub")
    assert state["calls"] == ["/catalog"] and not state["cdn_calls"]


async def test_policy_selection_change_rejected_before_network(hub_site, tmp_path):
    base, state = hub_site
    catalog(base, state)
    req = request(base, state)
    await finish(req, tmp_path)
    changed = req.model_copy(deep=True)
    changed.hub.include = ["*"]
    before = len(state["calls"]), len(state["cdn_calls"])
    with pytest.raises(ValueError, match="extraction policy"):
        await acquire_site(changed, tmp_path)
    assert before == (len(state["calls"]), len(state["cdn_calls"]))


async def test_expired_profile_after_discovery_repairs_pending_native_job(hub_site, tmp_path):
    base, state = hub_site
    catalog(base, state)
    state["auth"] = True
    preparation = prep(base, tmp_path)
    await prepare_session(preparation)
    req = request(
        base,
        state,
        max_stages_per_run=1,
        discovery=dict(access_profile="hub", profiles_dir=str(tmp_path / "profiles")),
        hub=dict(session_repairs=[preparation]),
    )
    out = tmp_path / "out"
    first = await acquire_site(req, out)
    assert first["states"] == {"complete": 1, "pending": 1}
    lease = ProfileLease("hub", tmp_path / "profiles")
    lease.data["expires_at"] = 0
    lease.dirty = True
    lease.close()
    final = await finish(req, out)
    assert final["pipeline_exhausted"] and len(state["cdn_calls"]) == 2
    native = jobs(out, "hub")[0]
    report = json.loads((out / "jobs" / native["id"] / "report.json").read_text())
    assert report["session_repairs"][0]["status"] == "verified"


async def test_changed_profile_identity_rejected_before_native_requests(hub_site, tmp_path):
    base, state = hub_site
    catalog(base, state)
    await prepare_session(prep(base, tmp_path))
    req = request(
        base,
        state,
        max_stages_per_run=1,
        discovery=dict(access_profile="hub", profiles_dir=str(tmp_path / "profiles")),
    )
    out = tmp_path / "out"
    await acquire_site(req, out)
    lease = ProfileLease("hub", tmp_path / "profiles")
    lease.data["id"] = "different-account-identity"
    lease.data["access_bindings"] = {}
    lease.dirty = True
    lease.close()
    before = len(state["calls"])
    with pytest.raises(ValueError, match="profile identity"):
        await acquire_site(req, out)
    assert len(state["calls"]) == before and not state["cdn_calls"]
