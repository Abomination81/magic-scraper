# ruff: noqa: F401, F811
"""Renewal cannot broaden export scope or erase durable budgets and failures."""

import json
import time
from contextlib import closing

import pytest

from browser_content_fixture import content_auth_site
from browser_renewal_fixture import renewal_site, FORM
from test_browser_renewal import preparation, request
from test_browser_files import manifest
from magic_scraper.explore import explore
from magic_scraper.sessions import ProfileLease, prepare_session


@pytest.mark.parametrize("path,status", [("/auto", 200), ("/auto", 401), ("/popup", 200), ("/frame", 403)])
async def test_navigation_popup_and_frame_renewal(renewal_site, tmp_path, path, status):
    base, state = renewal_site
    profiles = tmp_path / "profiles"
    await prepare_session(preparation(base, profiles))
    state.update(epoch=1, status=status)
    req = request(base, profiles)
    req.url, req.max_action_depth = base + path, 4
    result, report = await explore(req, tmp_path / "ui")
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    assert len(result["browser_renewal"]["attempts"]) == 1
    target = result["browser_renewal"]["attempts"][0]["targets"][0]["key"]
    if path == "/auto":
        assert target == "root"
    else:
        assert [t["status"] for t in report["ui"]["transitions"] if t["action_id"] == target] == [
            "failed",
            "observed",
        ]


@pytest.mark.parametrize("damage", ["prefix", "sha", "type", "readiness"])
async def test_failed_preparation_rolls_back_and_lifetime_attempts_survive(
    content_auth_site, tmp_path, monkeypatch, damage
):
    base, state = content_auth_site
    profiles, out = tmp_path / "profiles", tmp_path / "ui"
    await prepare_session(preparation(base, profiles))
    req = request(base, profiles, max_session_repair_attempts=2)
    file = req.session_repair.probes[0].file
    if damage == "prefix":
        file.expected_prefix_hex = b"wrong,header".hex()
    elif damage == "sha":
        file.expected_sha256 = "0" * 64
    elif damage == "type":
        file.content_types = ["application/pdf"]
    else:
        req.session_repair.ready_selector = "#missing"
        req.session_repair.max_seconds = 1
    state["epoch"] = 1
    before_prepare = []

    async def checked(candidate, **kwargs):
        path = profiles / "renewal.json"
        saved = path.read_bytes()
        before_prepare.append(saved)
        try:
            return await prepare_session(candidate, **kwargs)
        finally:
            assert path.read_bytes() == saved

    monkeypatch.setattr("magic_scraper.browser_repair.prepare_session", checked)
    for count in (1, 2):
        hits = sum(state["hits"].values())
        result, _ = await explore(req, out)
        assert result["ui_frontier_status"] == "partial"
        assert len(result["browser_renewal"]["attempts"]) == count
        assert result["browser_renewal"]["attempts"][-1]["status"] == "failed"
        assert result["metrics"]["requests"] == sum(state["hits"].values()) - hits
    hits = dict(state["hits"])
    result, _ = await explore(req, out)
    assert result["metrics"]["requests"] == 0 and hits == dict(state["hits"])
    assert result["browser_renewal"]["stop_reason"] == "browser_renewal_lifetime_attempt_budget"
    assert len(before_prepare) == 2
    assert len(manifest(out)["records"]) == 2


@pytest.mark.parametrize("hold", ["retry_at", "native_retry_hold"])
async def test_held_failure_keeps_origin_cooldown(content_auth_site, tmp_path, hold):
    base, state = content_auth_site
    profiles, out = tmp_path / "profiles", tmp_path / "ui"
    await prepare_session(preparation(base, profiles))
    req = request(base, profiles, max_session_repairs=0)
    state["epoch"] = 1
    await explore(req, out)
    with closing(ProfileLease("renewal", profiles)) as lease:
        lease.data["access"][base][hold] = time.time() + 600 if hold == "retry_at" else "unknown"
        lease.dirty = True
    req.max_session_repairs = 1
    hits = dict(state["hits"])
    result, _ = await explore(req, out)
    assert result["metrics"]["requests"] == 0 and hits == dict(state["hits"])
    assert not result["browser_renewal"]["attempts"]
    assert result["browser_renewal"]["stop_reason"] == "browser_renewal_cooldown"


@pytest.mark.parametrize("mode", ["wrong_query", "mixed"])
async def test_unmatched_and_mixed_format_failures_do_not_renew(renewal_site, tmp_path, mode):
    base, state = renewal_site
    profiles = tmp_path / "profiles"
    await prepare_session(preparation(base, profiles))
    req = request(base, profiles)
    if mode == "wrong_query":
        req.session_repair.probes[0].url += "?page=2"
    else:
        state["mode"] = mode
    state["epoch"] = 1
    starts = state["hits"]["/start"]
    result, _ = await explore(req, tmp_path / "ui")
    assert result["ui_frontier_status"] == "partial"
    assert not result["browser_renewal"]["attempts"] and state["hits"]["/start"] == starts


@pytest.mark.parametrize("native,expired", [(False, True), (True, True), (True, False)])
async def test_actual_read_form_uses_declared_private_template(renewal_site, tmp_path, native, expired):
    from magic_scraper.request_templates import save_request
    from magic_scraper.session_probe import SessionProbe

    base, state = renewal_site
    profiles, templates = tmp_path / "profiles", tmp_path / "templates"
    prep = preparation(base, profiles)
    ref = save_request(base + FORM, "POST", {"where": "kind=1"}, templates, body_encoding="form")
    prep.requests_dir = str(templates)
    prep.probes = [
        SessionProbe(
            url=base + FORM,
            method="POST",
            request_ref=ref,
            allow_read_post=True,
            response_kind="file",
            file=prep.probes[0].file,
        )
    ]
    await prepare_session(prep)
    req = request(base, profiles)
    req.session_repair, req.url = prep, base + "/post"
    if not native:
        req.native_downloads = None
    req.allowed_read_posts = [base + FORM]
    state["epoch"] = int(expired)
    before = sum(state["hits"].values())
    bodies_before = len(state["bodies"])
    result, report = await explore(req, tmp_path / "ui")
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    assert len(result["browser_renewal"]["attempts"]) == int(expired)
    assert state["bodies"] and set(state["bodies"]) == {"where=kind%3D1"}
    assert len(state["bodies"]) - bodies_before == (3 if expired else 1)
    assert result["metrics"]["requests"] == sum(state["hits"].values()) - before
    captures = manifest(tmp_path / "ui")["records"]
    assert len(captures) == 1 + int(expired)
    assert sum(c["inspection"]["eligible"] for c in captures) == 1
    if native:
        assert all(
            c["schema_version"] == 3 and c["inspection"]["response"]["mode"] == "browser" for c in captures
        )
        rows = [json.loads(s) for s in (tmp_path / "ui/native-responses.jsonl").read_text().splitlines()]
        assert len(rows) == 1 + int(expired)
        assert all(r["source"] == "playwright_response" and r["status"] == 200 for r in rows)
        assert all("fetch_id" not in r and "frame_id" not in r for r in rows)
    hits = dict(state["hits"])
    reuse, _ = await explore(req, tmp_path / "ui")
    assert reuse["metrics"]["requests"] == 0 and hits == dict(state["hits"])


async def test_browser_and_preparation_share_request_budget(content_auth_site, tmp_path):
    base, state = content_auth_site
    profiles, out = tmp_path / "profiles", tmp_path / "ui"
    await prepare_session(preparation(base, profiles))
    state["epoch"] = 1
    req = request(base, profiles)
    req.max_requests = 3
    result, _ = await explore(req, out)
    assert result["metrics"]["requests"] == 3
    assert not result["browser_renewal"]["attempts"]
    req.max_requests = 100
    result, report = await explore(req, out)
    assert result["ui_frontier_status"] == "exhausted", report["ui"]


async def test_repair_does_not_replay_unrelated_failure(renewal_site, tmp_path):
    base, state = renewal_site
    profiles, out = tmp_path / "profiles", tmp_path / "ui"
    await prepare_session(preparation(base, profiles))
    state.update(epoch=1, mode="unrelated")
    req = request(base, profiles)
    result, report = await explore(req, out)
    assert result["ui_frontier_status"] == "partial" and result["ui_failed_branches"] == 1, report["ui"]
    assert len(result["browser_renewal"]["attempts"]) == 1
    assert state["hits"]["/missing.csv"] == 1
    assert any(c["name"] == "export.csv" and c["inspection"]["eligible"] for c in manifest(out)["records"])
    before = dict(state["hits"])
    await explore(req, out)
    assert before == dict(state["hits"])


async def test_ambiguous_candidates_require_all_matching_contexts(renewal_site, tmp_path):
    base, state = renewal_site
    profiles, out = tmp_path / "profiles", tmp_path / "ui"
    await prepare_session(preparation(base, profiles))
    state.update(epoch=1, mode="double")
    result, report = await explore(request(base, profiles), out)
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    attempt = result["browser_renewal"]["attempts"][0]
    assert any(len(i["contexts"]) == 2 for i in attempt["targets"][0]["evidence"]["issues"])
