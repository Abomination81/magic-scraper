# ruff: noqa: F401, F811
# Imported pytest fixtures are injected into test function parameters.

"""Actual expiry/renewal preserves file eligibility and exact operation authority."""

import json
from contextlib import closing
from pathlib import Path
import pytest
from browser_content_fixture import content_auth_site
from test_browser_files import request, manifest
from test_native_downloads import options
from magic_scraper.access import AccessController
from magic_scraper.acquisition import acquire_site
from magic_scraper.acquisition_spec import AcquisitionRequest
from magic_scraper.sessions import PrepareSessionRequest, ProfileLease, prepare_session
from magic_scraper.browser_file_spec import BrowserFile, manifest as sealed_manifest
from magic_scraper.delimited import extract_delimited
from magic_scraper.delimited_spec import DelimitedRequest


def rows(path):
    return [json.loads(x) for x in Path(path).read_text().splitlines() if x]


@pytest.mark.parametrize("native", [True, False])
async def test_scoped_expiry_repair_keeps_good_data_and_unrelated_gate(content_auth_site, tmp_path, native):
    base, state = content_auth_site
    profiles = tmp_path / "profiles"
    out = tmp_path / "workflow"
    preparation = PrepareSessionRequest(
        url=base + "/start",
        ready_selector="#ready",
        access_profile="content",
        profiles_dir=str(profiles),
        browser="chromium",
        allow_private=True,
        respect_robots=False,
        delay=0,
        max_seconds=30,
        probes=[
            dict(
                url=base + "/export.csv",
                response_kind="file",
                file=dict(
                    name="export.csv", expected_prefix_hex=b"id,value\n".hex(), content_types=["text/csv"]
                ),
            )
        ],
    )
    original = await prepare_session(preparation)
    req = AcquisitionRequest.model_validate(
        dict(
            discovery=dict(
                url=base + "/",
                access_profile="content",
                profiles_dir=str(profiles),
                allow_private=True,
                respect_robots=False,
                delay=0,
                max_depth=0,
                conventional_documents=False,
                recover_links=False,
            ),
            browser_jobs=[options(base).model_dump(exclude_unset=True)],
            delimited=dict(delimiter=",", header="first_row"),
            follow_record_links=False,
            max_requests=100,
            max_seconds=120,
        )
    )
    if not native:
        req.browser_jobs[0].native_downloads = None
    state["epoch"] = 1
    first = await acquire_site(req, out)
    assert not first["pipeline_exhausted"]
    jobs = rows(out / "jobs.jsonl")
    browser = next(j for j in jobs if j["kind"] == "browser")
    bdir = out / "jobs" / browser["id"]
    initial = manifest(bdir)["records"]
    assert len(initial) == 2
    bad = next(c for c in initial if not c["inspection"]["eligible"])
    assert bad["inspection"]["classification"] == "authentication_required"
    good = next(c for c in initial if c["inspection"]["eligible"])
    # Each eligible captured source is immutable; an unrelated failed branch must
    # not delay extraction of this complete sibling.
    child = next(j for j in jobs if j["kind"] == "delimited")
    assert child["result"]["accepted"] and child["result"]["rows"] == 1
    kept = Path(child["artifacts"]["dataset"]["path"]).read_bytes()
    with closing(ProfileLease("content", profiles)) as lease:
        access = AccessController(lease.data["access"])
        operation = lease.operation_key(base + "/export.csv")
        assert access.gate(base + "/export.csv", operation) == "authentication_required"
        access.observe(base + "/other.csv", "forbidden")
        lease.data["access"] = access.states
        lease.dirty = True
    before = (profiles / "content.json").read_bytes()
    bad_probe = preparation.probes[0].model_copy(
        update={"file": preparation.probes[0].file.model_copy(update={"expected_sha256": "0" * 64})}
    )
    with pytest.raises(ValueError, match="SHA-256"):
        await prepare_session(preparation.model_copy(update={"probes": [bad_probe]}))
    assert (profiles / "content.json").read_bytes() == before
    repaired = await prepare_session(preparation)
    assert repaired["identity"] == original["identity"] and repaired["revision"] > original["revision"]
    with closing(ProfileLease("content", profiles)) as lease:
        assert AccessController(lease.data["access"]).gate(base + "/other.csv") == "forbidden"
        assert not AccessController(lease.data["access"]).gate(base + "/export.csv", operation)
    req.retry_failed = True
    final = await acquire_site(req, out)
    assert final["pipeline_exhausted"], final
    with closing(ProfileLease("content", profiles)) as lease:
        assert AccessController(lease.data["access"]).gate(base + "/other.csv") == "forbidden"
    readers = [j for j in rows(out / "jobs.jsonl") if j["kind"] == "delimited"]
    assert sorted(j["result"]["rows"] for j in readers) == [1, 10003]
    assert Path(child["artifacts"]["dataset"]["path"]).read_bytes() == kept
    assert next(c for c in manifest(bdir)["records"] if c["id"] == bad["id"]) == bad
    assert next(c for c in manifest(bdir)["records"] if c["id"] == good["id"]) == good
    before = dict(state["hits"])
    reuse = await acquire_site(req, out)
    assert reuse["requests_this_run"] == reuse["stages_this_run"] == 0 and before == dict(state["hits"])
    assert False in state["authorized"] and state["authorized"][-1] is True
    for p in out.rglob("*"):
        if p.is_file():
            assert b"FIXTURE_CONTENT_EPOCH_" not in p.read_bytes()


async def test_resealed_source_cannot_bless_quarantined_original(content_auth_site, tmp_path):
    from magic_scraper.explore import explore

    base, _ = content_auth_site
    out = tmp_path / "ui"
    await explore(request(base + "/", max_action_depth=1), out)
    raw = next(r for r in manifest(out)["records"] if not r["inspection"]["eligible"])
    raw["inspection"].update(classification="no_access_signal", eligible=True)
    raw["inspection"]["body"].update(classification="no_access_signal", reasons=[])
    raw["id"] = BrowserFile.model_validate(raw).identity()
    clone = tmp_path / "forged"
    (clone / "browser-blobs").mkdir(parents=True)
    (clone / "browser-blobs" / raw["sha256"]).write_bytes(
        (out / "browser-blobs" / raw["sha256"]).read_bytes()
    )
    (clone / "browser-files.json").write_text(json.dumps(sealed_manifest([raw])))
    with pytest.raises(ValueError, match="original payload"):
        extract_delimited(DelimitedRequest(source_dir=str(clone), delimiter=","), tmp_path / "records")
