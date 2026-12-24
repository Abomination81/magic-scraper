"""Real emitted files, durable resume, integrity and extraction contracts."""

import asyncio
import gc
import json
import pytest
from magic_scraper.explore import explore
from browser_file_fixture import file_site as fixture
from test_explore import policy

file_site = fixture


def request(url, **kw):
    return policy(
        url, capture_browser_files=True, **{"max_states": 30, "max_actions": 100, "max_seconds": 90, **kw}
    )


def manifest(out):
    return json.loads((out / "browser-files.json").read_text())


def expected(state):
    return ("id,value\n" + "".join(f"{i},row {i}\n" for i in range(state["rows"])) + state["suffix"]).encode()


@pytest.mark.parametrize("path", ["/blob", "/popup", "/frame", "/http"])
async def test_real_browser_files_survive_context_and_reuse(file_site, tmp_path, path):
    base, state = file_site
    out = tmp_path / "ui"
    req = request(base + path)
    result, report = await explore(req, out)
    assert result["ui_frontier_status"] == "exhausted", report["ui"]["transitions"]
    records = manifest(out)["records"]
    assert len(records) == 1, report["ui"]
    row = records[0]
    payload = out / "browser-blobs" / row["sha256"]
    assert payload.read_bytes() == expected(state)
    assert result["metrics"]["requests"] == sum(state["hits"].values())
    assert row["action_id"] and row["target_id"] and row["generation"]
    if path == "/popup":
        assert row["target_id"] != "root"
    if path != "/http":
        assert not state["hits"]["/payload.bin"]
    before = dict(state["hits"])
    again, _ = await explore(req, out)
    assert again["metrics"]["requests"] == again["ui_branches_this_run"] == 0 and before == dict(
        state["hits"]
    )
    assert payload.read_bytes() == expected(state)


@pytest.mark.parametrize("case", ["scope", "write", "robots", "redirect", "budget"])
async def test_native_download_is_guarded_before_network(file_site, tmp_path, case):
    base, state = file_site
    options = {}
    if case == "scope":
        state["native_href"] = base.replace("127.0.0.1", "localhost") + "/payload.bin"
    elif case == "write":
        state["native_href"] = "/delete"
    elif case == "robots":
        state["robots"] = "User-agent: *\nDisallow: /payload.bin\n"
        options["respect_robots"] = True
    else:
        state["native_href"] = "/redirect.bin"
        if case == "redirect":
            state["redirect"] = base.replace("127.0.0.1", "localhost") + "/payload.bin"
        else:
            options["max_requests"] = 3
    req = request(base + "/native-policy", **options)
    result, report = await explore(req, tmp_path / "ui")
    assert not state["hits"]["/payload.bin"] and not state["hits"]["/delete"], state["hits"]
    assert result["metrics"]["requests"] == sum(state["hits"].values())
    assert any(n.get("blocked") for n in report["ui"]["network"]), report["ui"]
    assert not manifest(tmp_path / "ui")["records"]
    if case == "budget":
        assert result["ui_pending_branches"] and report["ui"]["stop_reason"] == "request_budget"
        before = sum(state["hits"].values())
        req.max_requests = 30
        again, report = await explore(req, tmp_path / "ui")
        assert again["ui_frontier_status"] == "exhausted", report["ui"]
        assert again["metrics"]["requests"] == sum(state["hits"].values()) - before
        assert len(manifest(tmp_path / "ui")["records"]) == 1


@pytest.mark.parametrize("path", ["/native-policy", "/policy-frame"])
async def test_native_redirect_cookie_and_frame_provenance(file_site, tmp_path, path):
    base, state = file_site
    state["require_cookie"] = True
    state["native_href"] = "/redirect.bin"
    profile(base, tmp_path / "profiles")
    req = request(base + path, access_profile="file-fixture", profiles_dir=str(tmp_path / "profiles"))
    result, report = await explore(req, tmp_path / "ui")
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    assert state["denied"] == 0 and state["hits"]["/redirect.bin"] == state["hits"]["/payload.bin"] == 1
    assert result["metrics"]["requests"] == sum(state["hits"].values())
    native = [n for n in report["ui"]["network"] if n.get("interception")]
    assert len(native) == 2 and all(n["target_id"] == "root" for n in native)
    assert report["ui"]["target_attribution_complete"]
    row = manifest(tmp_path / "ui")["records"][0]
    assert row["profile_identity"] == "browser-files-profile" and row["target_id"] == "root"


@pytest.mark.parametrize(
    "option,small,large,path",
    [
        ("max_browser_file_bytes", 100, 200000, "/blob"),
        ("max_browser_files", 1, 3, "/two"),
        ("max_browser_active_downloads", 1, 3, "/two"),
        ("max_browser_download_seconds", 0.1, 3, "/http"),
    ],
)
async def test_capture_budgets_resume(file_site, tmp_path, option, small, large, path):
    base, state = file_site
    if option == "max_browser_download_seconds":
        state["delay"] = 0.5
    req = request(base + path, **{option: small})
    out = tmp_path / "ui"
    first, report = await explore(req, out)
    assert first["ui_pending_branches"] and report["ui"]["stop_reason"].startswith("browser_file_"), report[
        "ui"
    ]
    setattr(req, option, large)
    final, report = await explore(req, out)
    assert final["ui_frontier_status"] == "exhausted", report["ui"]
    assert len(manifest(out)["records"]) == (2 if path == "/two" else 1)


async def test_shared_bytes_keep_each_source_action_and_hash_paths(file_site, tmp_path):
    base, state = file_site
    state["name"] = "../../outside.csv"
    out = tmp_path / "ui"
    result, report = await explore(request(base + "/shared"), out)
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    records = manifest(out)["records"]
    assert len({r["sha256"] for r in records}) == 1 and len({r["action_id"] for r in records}) >= 2
    assert len(list((out / "browser-blobs").iterdir())) == 1
    assert not (tmp_path / "outside.csv").exists()


async def test_payload_corruption_rejected_without_browser(file_site, tmp_path):
    base, state = file_site
    out = tmp_path / "ui"
    req = request(base + "/blob")
    await explore(req, out)
    row = manifest(out)["records"][0]
    payload = out / "browser-blobs" / row["sha256"]
    payload.write_bytes(b"x" * row["bytes"])
    before = dict(state["hits"])
    with pytest.raises(ValueError, match="payload hash"):
        await explore(req, out)
    assert before == dict(state["hits"])


@pytest.mark.parametrize("kind", ["pdf", "parquet"])
async def test_generated_files_feed_real_extractors(file_site, tmp_path, kind):
    from magic_scraper.documents import extract_documents
    from magic_scraper.pdf_spec import PDFRequest
    from magic_scraper.parquet import ParquetRequest, extract_parquet

    base, state = file_site
    out = tmp_path / "ui"
    result, report = await explore(request(base + "/" + kind), out)
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    if kind == "pdf":
        extracted = extract_documents(
            PDFRequest(source_dir=str(out), ocr="never", tables="off"), tmp_path / "extracted"
        )
        assert extracted["accepted"]
        assert "Generated document evidence" in (tmp_path / "extracted/records.jsonl").read_text()
    else:
        opts = ParquetRequest(source_dir=str(out), max_rows_per_run=500)
        partial = extract_parquet(opts, tmp_path / "extracted")
        assert not partial["accepted"]
        opts.max_rows_per_run = 20000
        extracted = extract_parquet(opts, tmp_path / "extracted")
        assert extracted["accepted"] and extracted["rows"] == state["rows"]


@pytest.mark.parametrize("kind", ["pdf", "parquet"])
async def test_automatic_browser_file_acquisition(file_site, tmp_path, kind):
    from magic_scraper.acquisition import acquire_site
    from magic_scraper.acquisition_spec import AcquisitionRequest

    base, state = file_site
    req = AcquisitionRequest.model_validate(
        dict(
            discovery=dict(
                url=base + "/" + kind,
                allow_private=True,
                respect_robots=False,
                delay=0,
                max_depth=0,
                conventional_documents=False,
            ),
            browser_jobs=[request(base + "/" + kind, max_branches_per_run=1).model_dump(exclude_unset=True)],
            documents=dict(ocr="never", tables="off"),
            follow_record_links=False,
        )
    )
    out = tmp_path / "workflow"
    for _ in range(4):
        result = await acquire_site(req, out)
        if result["pipeline_exhausted"]:
            break
    assert result["pipeline_exhausted"], result
    jobs = [json.loads(x) for x in (out / "jobs.jsonl").read_text().splitlines()]
    extracted = [j for j in jobs if j["kind"] == kind]
    assert len(extracted) == 1 and extracted[0]["result"]["accepted"]
    refs = [json.loads(x) for x in (out / "native-files.jsonl").read_text().splitlines()]
    assert len(refs) == 1 and refs[0]["browser_capture"] and refs[0]["browser_report"]
    if kind == "parquet":
        assert extracted[0]["result"]["rows"] == state["rows"]
    before = dict(state["hits"])
    again = await acquire_site(req, out)
    assert again["requests_this_run"] == again["stages_this_run"] == 0 and before == dict(state["hits"])


def test_default_file_policy_identity_and_contradictory_acquisition():
    from magic_scraper.acquisition_spec import AcquisitionRequest

    old = policy("https://publisher.test").model_dump()
    assert "capture_browser_files" not in old and not any(k.startswith("max_browser_file") for k in old)
    assert request("https://publisher.test").discover_popups
    with pytest.raises(ValueError, match="requires download_files"):
        AcquisitionRequest.model_validate(
            dict(
                discovery=dict(url="https://publisher.test"),
                download_files=False,
                browser_jobs=[dict(url="https://publisher.test", capture_browser_files=True)],
            )
        )


async def test_delayed_file_event_window_is_capture_contract(file_site, tmp_path):
    base, _ = file_site
    req = request(base + "/delayed", max_browser_event_wait_seconds=0.1, settle_timeout=0.2)
    await explore(req, tmp_path / "early")
    assert not manifest(tmp_path / "early")["records"]
    req.max_browser_event_wait_seconds = 0.6
    with pytest.raises(ValueError, match="capture policy"):
        await explore(req, tmp_path / "early")
    result, report = await explore(req, tmp_path / "waited")
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    assert len(manifest(tmp_path / "waited")["records"]) == 1


async def test_completed_file_survives_other_transfer_timeout(file_site, tmp_path):
    base, state = file_site
    state["delay"] = 0.5
    out = tmp_path / "ui"
    req = request(base + "/partial", max_browser_download_seconds=0.1)
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    unhandled = []
    loop.set_exception_handler(lambda _, event: unhandled.append(event))
    try:
        first, report = await explore(req, out)
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous)
    assert not unhandled
    assert first["ui_pending_branches"], report["ui"]
    records = manifest(out)["records"]
    assert len(records) == 1 and records[0]["scheme"] == "blob"
    first_hash = records[0]["sha256"]
    req.max_browser_download_seconds = 3
    result, report = await explore(req, out)
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    records = manifest(out)["records"]
    assert len(records) == 2 and {r["scheme"] for r in records} == {"blob", "http"}
    assert {r["sha256"] for r in records} == {first_hash}


async def test_uncommitted_staging_pruned_and_sealed_manifest_checked(file_site, tmp_path):
    import hashlib
    from magic_scraper.browser_file_source import BrowserFileSource
    from magic_scraper.browser_file_spec import manifest as sealed_manifest
    from magic_scraper.parquet import ParquetRequest

    base, state = file_site
    out = tmp_path / "ui"
    req = request(base + "/blob")
    await explore(req, out)
    row = manifest(out)["records"][0]
    orphan = b"orphan"
    key = hashlib.sha256(orphan).hexdigest()
    (out / "browser-blobs" / key).write_bytes(orphan)
    stage = out / "browser-staging" / ("0" * 32 + ".part")
    stage.write_bytes(b"incomplete")
    before = dict(state["hits"])
    await explore(req, out)
    assert before == dict(state["hits"]) and not stage.exists() and not (out / "browser-blobs" / key).exists()
    assert (out / "browser-blobs" / row["sha256"]).read_bytes() == expected(state)
    corrupted = dict(row)
    corrupted["source_url_hash"] = "0" * 64
    (out / "browser-files.json").write_text(json.dumps(sealed_manifest([corrupted])))
    source = BrowserFileSource(out, ParquetRequest(source_dir=str(out)))
    with pytest.raises(ValueError, match="capture identity"):
        source.open()
    assert before == dict(state["hits"])


def profile(base, folder):
    import time
    from magic_scraper.sessions import ProfileLease

    lease = ProfileLease("file-fixture", folder, create=True)
    lease.data = dict(
        schema_version=1,
        id="browser-files-profile",
        revision=0,
        origins=[base],
        expires_at=time.time() + 3600,
        headers={},
        credential_policy="scoped",
        storage={
            "origins": [],
            "cookies": [
                {
                    "name": "magicfiles",
                    "value": "FIXTURE_BROWSER_FILE_COOKIE_35",
                    "domain": "127.0.0.1",
                    "path": "/",
                    "expires": time.time() + 3600,
                    "httpOnly": True,
                    "secure": False,
                    "sameSite": "Lax",
                }
            ],
        },
    )
    lease.dirty = True
    lease.close()


async def test_cookie_bound_popup_file_and_replacement_identity(file_site, tmp_path):
    from magic_scraper.sessions import ProfileLease

    base, state = file_site
    state["require_cookie"] = True
    profiles = tmp_path / "profiles"
    profile(base, profiles)
    req = request(
        base + "/popup-parquet",
        access_profile="file-fixture",
        profiles_dir=str(profiles),
        max_branches_per_run=1,
    )
    out = tmp_path / "ui"
    for _ in range(5):
        result, report = await explore(req, out)
        if result["ui_frontier_status"] == "exhausted":
            break
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    records = manifest(out)["records"]
    assert len(records) == 1 and records[0]["profile_identity"] == "browser-files-profile"
    assert records[0]["target_id"] != "root" and state["denied"] == 0
    for path in out.rglob("*"):
        if path.is_file():
            assert b"FIXTURE_BROWSER_FILE_COOKIE_35" not in path.read_bytes()
    lease = ProfileLease("file-fixture", profiles)
    lease.data["id"] = "different-profile"
    lease.data.pop("access_bindings", None)
    lease.dirty = True
    lease.close()
    before = dict(state["hits"])
    with pytest.raises(ValueError, match="identity changed"):
        await explore(req, out)
    assert before == dict(state["hits"])
