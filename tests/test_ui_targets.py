"""Real popup controls, opener continuity, durable replay and acquisition handoffs."""

import json
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from magic_scraper.explore import explore
from magic_scraper.ui_targets import BrowserTargets
from test_explore import PAGES, policy, ui_site as original_fixture
from popup_fixture import popup_api_site as api_fixture

popup_api_site = api_fixture


@pytest.fixture
def popup_site(monkeypatch):
    pages = {
        "/windows": """<script>window.dataGroup='public';</script>
          <button id=open onclick="window.open('/popup','data-window');this.disabled=true">Open records</button>""",
        "/popup": """<button id=menu aria-expanded=false onclick="this.setAttribute('aria-expanded','true');document.querySelector('#records').hidden=false">Menu</button>
          <button hidden id=records onclick="if(window.opener.dataGroup==='public'){fetch('/api/'+['menu','rows'].join('-'));this.disabled=true}">Show records</button>""",
        "/blank-link": '<a id=open href="/popup" target="_blank" rel="opener" onclick="this.hidden=true">Open records</a><script>window.dataGroup="public"</script>',
        "/nested": """<button id=open onclick="window.open('/middle','middle-window');this.disabled=true">Open middle</button>""",
        "/middle": """<button id=open onclick="window.open('/leaf','leaf-window');this.disabled=true">Open nested</button>""",
        "/leaf": """<button id=records onclick="fetch('/api/nested');this.disabled=true">Show nested records</button>""",
        "/twins": """<button id=open onclick="window.open('/leaf');window.open('/leaf');this.disabled=true">Open both</button>""",
        "/outside-popup": """<button id=open onclick="window.open('http://localhost:1/never');this.disabled=true">Open other</button>""",
        "/close-root": """<button id=open onclick="let p=window.open('/close-child','child');this.disabled=true">Open closing result</button>""",
        "/close-child": """<button id=close onclick="window.opener.close();this.disabled=true">Show standalone</button><button id=records onclick="fetch('/api/standalone');this.disabled=true">Show records</button>""",
    }
    for path, body in pages.items():
        monkeypatch.setitem(PAGES, path, body)
    yield from original_fixture.__wrapped__()


def request(url, **kwargs):
    return policy(
        url, discover_popups=True, **{"max_states": 30, "max_actions": 100, "max_seconds": 90, **kwargs}
    )


async def test_popup_menu_discovers_api_with_opener_and_reuses_checkpoint(popup_site, tmp_path):
    base, hits, _ = popup_site
    req = request(base + "/windows", max_branches_per_run=1)
    for _ in range(10):
        result, report = await explore(req, tmp_path / "ui")
        assert not result["ui_failed_branches"], report["ui"]["transitions"]
        if result["ui_frontier_status"] == "exhausted":
            break
    assert result["ui_frontier_status"] == "exhausted", report["ui"]["deferred"]
    assert any(op["url"] == base + "/api/menu-rows" for op in report["api_catalog"])
    states = report["ui"]["states"]
    child = next(t for s in states for t in s["targets"] if t["id"] != "root")
    assert child["opener"] == child["creator"] == "root" and child["created_action"]
    assert all(c["target_id"] == f["target_id"] for s in states for f in s["frames"] for c in f["controls"])
    requests = [n for n in report["ui"]["network"] if n["url"] == base + "/api/menu-rows"]
    assert requests and all(
        n["target_id"] == child["id"] and n["action_id"] == n["target_action_id"] for n in requests
    )
    assert any(e["relation"] == "opens_target" for e in report["graph"]["edges"])
    before = dict(hits)
    again, reused = await explore(req, tmp_path / "ui")
    assert again["metrics"]["requests"] == 0 and dict(hits) == before
    assert reused["ui"]["states"] == states


@pytest.mark.parametrize("path", ["/blank-link", "/nested"])
async def test_new_targets_keep_real_window_context(popup_site, tmp_path, path):
    base, _, _ = popup_site
    result, report = await explore(request(base + path, max_action_depth=3), tmp_path / "ui")
    assert not result["ui_failed_branches"], report["ui"]["transitions"]
    target = "menu-rows" if path == "/blank-link" else "nested"
    assert any(op["url"] == base + "/api/" + target for op in report["api_catalog"]), report["ui"]["deferred"]
    assert max(len(s["targets"]) for s in report["ui"]["states"]) == (2 if path == "/blank-link" else 3)


async def test_target_budget_can_increase_and_ambiguous_creation_fails(popup_site, tmp_path):
    base, _, _ = popup_site
    req = request(base + "/windows", max_targets=1)
    result, report = await explore(req, tmp_path / "budget")
    assert (
        result["ui_frontier_status"] == "partial" and report["ui"]["stop_reason"] == "browser_target_budget"
    )
    req.max_targets = 4
    result, report = await explore(req, tmp_path / "budget")
    assert result["ui_frontier_status"] == "exhausted", report["ui"]["deferred"]
    result, report = await explore(request(base + "/twins"), tmp_path / "ambiguous")
    assert result["ui_failed_branches"]
    assert any(t.get("reason") == "browser_target_creation_ambiguous" for t in report["ui"]["transitions"])


async def test_out_of_scope_target_is_explicitly_excluded(popup_site, tmp_path):
    base, _, _ = popup_site
    result, report = await explore(request(base + "/outside-popup"), tmp_path / "ui")
    assert not result["ui_failed_branches"], report["ui"]["transitions"]
    assert any(d["reason"] == "request_scope_or_address" for d in report["ui"]["deferred"])
    assert any(t["status"] == "excluded" for s in report["ui"]["states"] for t in s["targets"])


async def test_popup_navigation_waits_for_frame_after_request_failure():
    branch = Mock(active={"action_id": "open"})
    branch.e.request = request("http://127.0.0.1/")
    branch.e.limit_reason = ""
    branch.page.url = branch.e.request.url
    branch.page.is_closed.return_value = False
    targets = BrowserTargets(branch)
    navigation = Mock(url="http://localhost:1/never")
    navigation.is_navigation_request.return_value = True
    del navigation.frame  # Playwright has reported the request but has no page yet.
    record = {}
    branch.exchanges = {navigation: record}
    targets.request(navigation, record)
    assert await targets.loading()

    popup = Mock(url="chrome-error://chromewebdata/", opener=AsyncMock(return_value=branch.page))
    popup.is_closed.return_value = False
    popup.evaluate = AsyncMock(return_value="")
    navigation.frame = Mock(page=popup, parent_frame=None)
    targets.created(popup)
    assert await targets.loading()
    assert "target_pending" not in record
    root, child = await targets.descriptors()
    assert not await targets.loading()
    assert child["status"] == "excluded" and child["opener"] == root["id"]
    assert child["initial_url"] == navigation.url and record["target_id"] == child["id"]


def test_default_identity_stays_unchanged():
    req = policy("https://publisher.test")
    assert "discover_popups" not in req.model_dump() and "max_targets" not in req.model_dump()
    assert "max_target_wait_seconds" not in req.model_dump()


async def test_delayed_navigation_budget_resumes(popup_api_site, tmp_path):
    base, state = popup_api_site
    req = request(base + "/delayed-navigation", max_target_wait_seconds=0.1, settle_timeout=0.2)
    result, report = await explore(req, tmp_path / "ui")
    assert result["ui_pending_branches"] and report["ui"]["stop_reason"] == "target_navigation_budget", (
        report["ui"]
    )
    req.max_target_wait_seconds = 2
    result, report = await explore(req, tmp_path / "ui")
    assert result["ui_frontier_status"] == "exhausted", report["ui"]["transitions"]
    assert state["hits"]["/api/fast"]


@pytest.mark.parametrize("path,depth", [("/frame-popup", 2), ("/close-opener", 4)])
async def test_frame_and_closed_opener_controls(popup_api_site, tmp_path, path, depth):
    base, state = popup_api_site
    result, report = await explore(request(base + path, max_action_depth=depth), tmp_path / "ui")
    assert not result["ui_failed_branches"], report["ui"]["transitions"]
    assert state["hits"]["/api/fast"]
    if path == "/frame-popup":
        assert any(
            c["frame_path"] and c["target_id"] != "root"
            for s in report["ui"]["states"]
            for f in s["frames"]
            for c in f["controls"]
        )
    else:
        assert any(t["status"] == "closed" for s in report["ui"]["states"] for t in s["targets"])


async def test_late_response_keeps_request_start_action_and_target(popup_api_site, tmp_path):
    base, _ = popup_api_site
    result, report = await explore(
        request(base + "/late", settle_timeout=0.3, max_action_depth=2), tmp_path / "ui"
    )
    assert not result["ui_failed_branches"], report["ui"]["transitions"]
    network = report["ui"]["network"]
    slow = [n for n in network if n["url"].endswith("/api/delayed") and n.get("body_hash")]
    fast = [n for n in network if n["url"].endswith("/api/fast") and n.get("body_hash")]
    assert slow and fast
    assert slow[-1]["target_id"] == fast[-1]["target_id"] != "root"
    assert slow[-1]["action_id"] != fast[-1]["action_id"]
    assert slow[-1]["action_id"] == slow[-1]["target_action_id"]


async def test_changed_popup_and_corrupt_target_are_not_replayed(popup_api_site, tmp_path):
    base, state = popup_api_site
    req = request(base + "/", max_branches_per_run=1)
    first, report = await explore(req, tmp_path / "changed")
    assert first["ui_pending_branches"]
    state["revision"] = "changed"
    result, report = await explore(req, tmp_path / "changed")
    assert result["ui_failed_branches"] and any(
        t.get("reason") == "replay_state_changed" for t in report["ui"]["transitions"]
    )
    state["revision"] = "stable"
    await explore(req, tmp_path / "corrupt")
    with sqlite3.connect(tmp_path / "corrupt/ui.sqlite3") as db:
        db.execute("UPDATE entries SET body='{}' WHERE kind='state'")
    count = dict(state["hits"])
    with pytest.raises(ValueError, match="corrupt"):
        await explore(req, tmp_path / "corrupt")
    assert count == dict(state["hits"])


async def test_popup_graphql_to_exact_automatic_acquisition(popup_api_site, tmp_path):
    from magic_scraper.acquisition import acquire_site
    from magic_scraper.acquisition_spec import AcquisitionRequest

    base, state = popup_api_site
    browser = request(base + "/", max_branches_per_run=1).model_dump(exclude_unset=True)
    req = AcquisitionRequest.model_validate(
        dict(
            discovery=dict(
                url=base + "/",
                allow_private=True,
                respect_robots=False,
                delay=0,
                conventional_documents=False,
                max_depth=0,
            ),
            browser_jobs=[browser],
            harvest=dict(delay=0, max_pages=2),
            follow_record_links=False,
        )
    )
    out = tmp_path / "flow"
    for _ in range(30):
        result = await acquire_site(req, out)
        if result["pipeline_exhausted"]:
            break
    jobs = [json.loads(x) for x in (out / "jobs.jsonl").read_text().splitlines()]
    assert result["pipeline_exhausted"], jobs
    browser_report = json.loads(next((out / "jobs").glob("*/report.json")).read_text())
    assert browser_report["ui"]["unresolved_target_requests"] == 0
    assert all(n.get("target_id") for n in browser_report["ui"]["network"] if not n.get("blocked"))
    api = [j for j in jobs if j["kind"] == "api"]
    assert len(api) == 1
    rows = [json.loads(x) for x in Path(api[0]["artifacts"]["dataset"]["path"]).read_text().splitlines()]
    assert rows == [{"id": f"north-{i}", "region": "north"} for i in range(state["total"])]
    assoc = [json.loads(x) for x in (out / "associations.jsonl").read_text().splitlines()]
    sources = [x["source"] for x in assoc if "capture" in x["source"]]
    assert sources and all("browser_report" in s for s in sources)
    proof = json.loads(Path(sources[-1]["browser_report"]["path"]).read_text())
    assert any(
        n.get("request_ref") == sources[-1]["request_ref"] and n.get("target_id") != "root"
        for n in proof["ui"]["network"]
    )
    before = dict(state["hits"])
    reused = await acquire_site(req, out)
    assert reused["requests_this_run"] == reused["stages_this_run"] == 0 and dict(state["hits"]) == before


async def test_auto_browser_measures_required_popup_support(popup_api_site, tmp_path):
    base, _ = popup_api_site
    result, report = await explore(
        request(base + "/frame-popup", browser="auto", max_action_depth=2), tmp_path / "ui"
    )
    assert not result["ui_failed_branches"], report["ui"]["transitions"]
    caps = [
        n["capabilities"]
        for n in report["ui"]["capabilities"]
        if n.get("engine") == result["browser_engine"] and "popups" in n.get("capabilities", {})
    ]
    assert caps and all(caps[-1].values())


@pytest.mark.parametrize("path", ["/named-reuse", "/written", "/generated-host"])
async def test_named_target_reuse_and_generated_document(popup_api_site, tmp_path, path):
    base, state = popup_api_site
    result, report = await explore(request(base + path, max_action_depth=3), tmp_path / "ui")
    assert not result["ui_failed_branches"], report["ui"]["transitions"]
    assert state["hits"]["/api/fast"]
    assert max(len(s["targets"]) for s in report["ui"]["states"]) == (3 if path == "/generated-host" else 2)
    assert any(op["url"] == base + "/api/fast" for op in report["api_catalog"])
    assert any(
        n["url"] == base + "/api/fast" and n.get("body_hash") and n.get("target_id") != "root"
        for n in report["ui"]["network"]
    )
    if path == "/named-reuse":
        assert state["hits"]["/leaf?second"]
        assert len({t["id"] for s in report["ui"]["states"] for t in s["targets"]}) == 2
    else:
        assert any(t["url"] == "about:blank" for s in report["ui"]["states"] for t in s["targets"])
        assert any(
            f["url"] == base + "/written" and t["url"] == "about:blank" and f["target_id"] == t["id"]
            for s in report["ui"]["states"]
            for f in s["frames"]
            for t in s["targets"]
        )


async def test_generated_popup_keeps_read_and_origin_policy(popup_api_site, popup_site, tmp_path):
    base, state = popup_api_site
    outside, hits, _ = popup_site
    state["generated_payload"] = (
        '<button id=fast onclick="'
        "fetch('/api/fast');"
        "fetch('/api/unknown-write',{method:'POST',body:'{}'});"
        f"fetch('{outside}/api/outside');"
        'this.disabled=true">Show records</button>'
    )
    result, report = await explore(request(base + "/written", max_action_depth=3), tmp_path / "ui")
    assert not result["ui_failed_branches"], report["ui"]["transitions"]
    assert state["hits"]["/api/fast"] == 1
    assert state["hits"]["POST /api/unknown-write"] == 0
    assert hits["/api/outside"] == 0
    assert any(op["url"] == base + "/api/fast" for op in report["api_catalog"])
    assert any(d["reason"] == "request_scope_or_address" for d in report["ui"]["deferred"])
    assert any(
        d["reason"] in {"potential_write_route", "non_read_request_not_enabled"}
        for d in report["ui"]["deferred"]
    )


@pytest.mark.parametrize("mode", ["events", "files"])
async def test_generated_capture_mode_reports_native_interception_gap(popup_api_site, tmp_path, mode):
    base, state = popup_api_site
    options = (
        {"event_capture": {"window_seconds": 0.1}} if mode == "events" else {"capture_browser_files": True}
    )
    result, report = await explore(request(base + "/written", max_action_depth=3, **options), tmp_path / "ui")
    assert state["hits"]["/api/fast"] == 0
    assert any(
        d["reason"] == "generated_document_network_capture_unavailable" for d in report["ui"]["deferred"]
    )
    if mode == "events":
        assert not result["events"]["capture_complete"]
