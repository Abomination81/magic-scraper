# ruff: noqa: F401, F811
"""Verified automatic renewal of expired browser exports with durable ownership."""

import json
import time
from contextlib import closing
from pathlib import Path

import pytest

from browser_content_fixture import content_auth_site
from test_browser_files import manifest
from test_native_downloads import options
from magic_scraper.access import AccessController
from magic_scraper.acquisition import acquire_site
from magic_scraper.acquisition_spec import AcquisitionRequest
from magic_scraper.explore import explore
from magic_scraper.sessions import PrepareSessionRequest, ProfileLease, prepare_session


def preparation(base, profiles):
    return PrepareSessionRequest(
        url=base + "/start",
        ready_selector="#ready",
        access_profile="renewal",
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


def request(base, profiles, **updates):
    return options(base).model_copy(
        update=dict(
            access_profile="renewal",
            profiles_dir=str(profiles),
            session_repair=preparation(base, profiles),
            max_requests=100,
            max_seconds=90,
            **updates,
        )
    )


@pytest.mark.parametrize("native", [True, False])
async def test_expired_cookie_renews_matching_export_and_keeps_quarantine(
    content_auth_site, tmp_path, native
):
    base, state = content_auth_site
    profiles, out = tmp_path / "profiles", tmp_path / "ui"
    original = await prepare_session(preparation(base, profiles))
    with closing(ProfileLease("renewal", profiles)) as lease:
        access = AccessController(lease.data["access"])
        access.observe(base + "/other.csv", "forbidden")
        lease.data["access"] = access.states
        lease.dirty = True
    req = request(base, profiles)
    if not native:
        req.native_downloads = None
    state["epoch"] = 1
    before = sum(state["hits"].values())
    result, report = await explore(req, out)
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    assert result["metrics"]["requests"] == sum(state["hits"].values()) - before
    renewal = result["browser_renewal"]
    assert len(renewal["attempts"]) == 1 and renewal["attempts"][0]["status"] == "verified"
    assert list(renewal["attempts"][0]["replayed"].values()) == ["observed"]
    captures = manifest(out)["records"]
    assert len(captures) == 3 and sum(not c["inspection"]["eligible"] for c in captures) == 1
    with closing(ProfileLease("renewal", profiles)) as lease:
        assert lease.data["id"] == original["identity"]
        assert lease.data["revision"] > original["revision"]
        assert AccessController(lease.data["access"]).gate(base + "/other.csv") == "forbidden"
    before = dict(state["hits"])
    again, _ = await explore(req, out)
    assert again["metrics"]["requests"] == 0 and before == dict(state["hits"])
    assert again["browser_renewal"]["attempts"] == renewal["attempts"]
    for p in out.rglob("*"):
        if p.is_file():
            assert b"FIXTURE_CONTENT_EPOCH_" not in p.read_bytes()


async def test_held_renewal_resumes_acquisition_without_broad_retry(content_auth_site, tmp_path):
    base, state = content_auth_site
    profiles, out = tmp_path / "profiles", tmp_path / "workflow"
    await prepare_session(preparation(base, profiles))
    browser = request(base, profiles, max_session_repairs=0)
    req = AcquisitionRequest.model_validate(
        dict(
            discovery=dict(
                url=base + "/",
                access_profile="renewal",
                profiles_dir=str(profiles),
                allow_private=True,
                respect_robots=False,
                delay=0,
                max_depth=0,
                conventional_documents=False,
                recover_links=False,
            ),
            browser_jobs=[browser.model_dump(exclude_unset=True)],
            delimited=dict(delimiter=",", header="first_row"),
            follow_record_links=False,
            max_requests=100,
            max_seconds=120,
        )
    )
    state["epoch"] = 1
    first = await acquire_site(req, out)
    assert not first["pipeline_exhausted"]
    jobs = [json.loads(line) for line in (out / "jobs.jsonl").read_text().splitlines()]
    sibling = next(j for j in jobs if j["kind"] == "delimited")
    assert sibling["result"]["rows"] == 1
    kept = Path(sibling["artifacts"]["dataset"]["path"]).read_bytes()
    req.browser_jobs[0].max_session_repairs = 1
    final = await acquire_site(req, out)
    assert final["pipeline_exhausted"], final
    jobs = [json.loads(line) for line in (out / "jobs.jsonl").read_text().splitlines()]
    assert sorted(j["result"]["rows"] for j in jobs if j["kind"] == "delimited") == [1, 10003]
    assert Path(sibling["artifacts"]["dataset"]["path"]).read_bytes() == kept
    before = dict(state["hits"])
    again = await acquire_site(req, out)
    assert again["requests_this_run"] == again["stages_this_run"] == 0 and before == dict(state["hits"])


async def test_locally_expired_profile_is_renewed_before_browser_use(content_auth_site, tmp_path):
    from magic_scraper.service import execute

    base, state = content_auth_site
    profiles = tmp_path / "profiles"
    await prepare_session(preparation(base, profiles))
    with closing(ProfileLease("renewal", profiles)) as lease:
        lease.data["expires_at"] = time.time() - 1
        lease.dirty = True
    state["epoch"] = 1
    result, report = await execute(
        request(base, profiles), output=tmp_path / "ui", state_dir=tmp_path / "state"
    )
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    assert result["browser_renewal"]["attempts"][0]["targets"][0]["key"] == "profile"
    assert all(state["authorized"])
