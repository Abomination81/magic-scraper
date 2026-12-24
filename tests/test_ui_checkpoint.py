"""Cross-run browser behavior, atomic checkpoints and replay integrity."""

import asyncio
import json
import sqlite3
import sys
import time

import pytest
from filelock import FileLock

from magic_scraper.explore import explore
from magic_scraper.ui_checkpoint import UICheckpoint
from magic_scraper.sessions import ProfileLease
from magic_scraper.urls import origin
from test_explore import PAGES, policy, ui_site as ui_fixture


@pytest.fixture
def ui_site():
    yield from ui_fixture.__wrapped__()


async def finish(req, out, limit=50):
    for _ in range(limit):
        result, report = await explore(req, out)
        if result["ui_frontier_status"] == "exhausted":
            return result, report
        assert not result["ui_failed_branches"], report["ui"]["transitions"]
    pytest.fail("Eligible UI frontier did not exhaust")


async def test_resume_dependent_options_and_request_provenance(ui_site, tmp_path, monkeypatch):
    base, hits, _ = ui_site
    req = policy(
        base + "/selects", max_states=100, max_branches_per_run=2, max_action_depth=3, max_actions=100
    )
    out = tmp_path / "ui"
    first, report = await explore(req, out)
    assert first["resumable"] and not first["resumed"] and first["ui_pending_branches"]
    initial = {s["id"] for s in report["ui"]["states"]}
    result, report = await finish(req, out)
    assert result["resumed"] and initial <= {s["id"] for s in report["ui"]["states"]}
    urls = {n["url"] for n in report["ui"]["network"]}
    for query in ("country=us&city=ny", "country=us&city=sf", "country=uk&city=ldn", "country=uk&city=man"):
        assert any(query in url for url in urls), urls
    observed = [t["action_id"] for t in report["ui"]["transitions"] if t["status"] == "observed"]
    assert len(observed) == len(set(observed))
    assert all(n["action_id"] in observed for n in report["ui"]["network"] if n["phase"] == "exploration")
    assert report["ui"]["totals"]["branches"] == len(observed)
    before = dict(hits)
    artifacts = {
        p: p.read_bytes()
        for p in [
            out / "api-catalog.json",
            out / "site-graph.json",
            out / "dom-items.jsonl",
            *sorted((out / "states").glob("*.json")),
        ]
    }

    async def forbidden(*args):
        raise AssertionError("Completed reuse must not open a browser")

    monkeypatch.setattr("magic_scraper.browser_runtime.BrowserRuntime.__aenter__", forbidden)
    again, reused = await explore(req, out)
    assert again["ui_frontier_status"] == "exhausted" and again["metrics"]["requests"] == 0
    assert dict(hits) == before and reused["api_catalog"] == report["api_catalog"]
    assert reused["ui"]["totals"] == report["ui"]["totals"]
    assert all(p.read_bytes() == raw for p, raw in artifacts.items())


@pytest.mark.parametrize(
    "key,value",
    [
        ("max_actions", 0),
        ("max_states", 1),
        ("max_branches", 1),
        ("max_network_events", 1),
        ("max_checkpoint_bytes", 5000),
        ("max_checkpoint_record_bytes", 1100),
    ],
)
async def test_limit_can_increase_without_losing_branches(ui_site, tmp_path, key, value):
    base, _, _ = ui_site
    out = tmp_path / "ui"
    req = policy(base + ("/many" if key == "max_branches" else "/tabs"), max_states=30, max_action_depth=1)
    limited = req.model_copy(update={key: value})
    first, _ = await explore(limited, out)
    assert first["ui_frontier_status"] == "partial", first
    result, report = await finish(req, out)
    assert result["ui_frontier_status"] == "exhausted"
    if key == "max_branches":
        assert result["ui_states"] == 21
    else:
        assert any("/api/tab-rows" in op["url"] for op in report["api_catalog"])


@pytest.mark.parametrize("damage", ["payload", "missing_entry", "frontier_action"])
async def test_corrupt_checkpoint_is_rejected_before_browser(ui_site, tmp_path, monkeypatch, damage):
    base, hits, _ = ui_site
    out = tmp_path / "ui"
    req = policy(base + "/menus", max_branches_per_run=1)
    await explore(req, out)
    with sqlite3.connect(out / "ui.sqlite3") as db:
        if damage == "payload":
            db.execute("UPDATE entries SET body='{}' WHERE kind='state'")
        elif damage == "missing_entry":
            db.execute(
                "DELETE FROM entries WHERE rowid=(SELECT rowid FROM entries WHERE kind='frontier' LIMIT 1)"
            )
        else:
            from magic_scraper.batch_spec import digest
            from magic_scraper.recipes import canonical
            from magic_scraper.ui_checkpoint import manifest

            key, raw = db.execute("SELECT key,body FROM entries WHERE kind='frontier' LIMIT 1").fetchone()
            item = json.loads(raw)
            item[3][-1]["selector"] = "#different-control"
            raw = canonical(item)
            db.execute(
                "UPDATE entries SET body=?,hash=?,bytes=? WHERE kind='frontier' AND key=?",
                (raw, digest(raw), len(raw.encode()), key),
            )
            marks = {(k, v): (h, n) for k, v, h, n in db.execute("SELECT kind,key,hash,bytes FROM entries")}
            db.execute("UPDATE meta SET value=? WHERE key='manifest'", (canonical(manifest(marks)),))
            db.execute(
                "UPDATE meta SET value=? WHERE key='bytes'", (canonical(sum(v[1] for v in marks.values())),)
            )
    before = dict(hits)
    with pytest.raises(ValueError, match="checkpoint|frontier"):
        await explore(req, out)
    assert dict(hits) == before


async def test_contract_changes_and_lock_leave_checkpoint_intact(ui_site, tmp_path):
    base, hits, _ = ui_site
    req = policy(base + "/tabs", max_states=20, max_action_depth=1)
    out = tmp_path / "ui"
    await finish(req, out)
    before = dict(hits)
    for change in (
        {"max_controls": 7},
        {"max_action_depth": 2},
        {"url": base + "/menus"},
        {"form_values": {"#q": ["books"]}},
    ):
        with pytest.raises(ValueError, match="changed"):
            await explore(req.model_copy(update=change), out)
    with FileLock(out / "ui.lock"):
        with pytest.raises(ValueError, match="busy"):
            await explore(req, out)
    assert dict(hits) == before


async def test_changed_page_is_failed_and_explicit_retry_does_not_hide_drift(ui_site, tmp_path):
    base, hits, _ = ui_site
    req = policy(base + "/replay-drift")
    out = tmp_path / "ui"
    first, report = await explore(req, out)
    assert first["ui_failed_branches"] and any(
        t.get("reason") == "replay_state_changed" for t in report["ui"]["transitions"]
    )
    before = dict(hits)
    reused, _ = await explore(req, out)
    assert dict(hits) == before and reused["ui_failed_branches"]
    retry, report = await explore(req.model_copy(update={"retry_failed": True}), out)
    assert retry["ui_failed_branches"] and retry["ui_actions"] == 0
    assert len(report["ui"]["transitions"]) > len(first.get("transitions", []))


async def test_transaction_rollback_does_not_mark_branch_handled(ui_site, tmp_path, monkeypatch):
    base, _, _ = ui_site
    out = tmp_path / "ui"
    req = policy(base + "/tabs", max_states=20, max_action_depth=1)
    original = UICheckpoint.set

    def fail(self, key, value):
        if (
            key == "manifest"
            and self.db.execute("SELECT 1 FROM entries WHERE kind='transition' LIMIT 1").fetchone()
        ):
            raise RuntimeError("injected transaction failure")
        return original(self, key, value)

    with monkeypatch.context() as patch:
        patch.setattr(UICheckpoint, "set", fail)
        with pytest.raises(RuntimeError, match="injected"):
            await explore(req, out)
    with sqlite3.connect(out / "ui.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM entries WHERE kind='transition'").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM entries WHERE kind='frontier'").fetchone()[0] > 0
    assert (await finish(req, out))[0]["ui_frontier_status"] == "exhausted"


async def test_killed_cli_resumes_observed_states_and_pending_actions(ui_site, tmp_path, monkeypatch):
    base, _, _ = ui_site
    monkeypatch.setitem(
        PAGES,
        "/durable-many",
        "".join(f'<button id="b{i}" onclick="this.disabled=true">Show {i}</button>' for i in range(20)),
    )
    out = tmp_path / "ui"
    command = [
        sys.executable,
        "-m",
        "magic_scraper",
        "explore",
        base + "/durable-many",
        "--browser",
        "chromium",
        "--allow-private",
        "--ignore-robots",
        "--no-static",
        "--out",
        str(out),
        "--state-dir",
        str(tmp_path / "state"),
        "--max-action-depth",
        "1",
        "--max-states",
        "30",
        "--max-actions",
        "100",
        "--max-requests",
        "300",
        "--settle-ms",
        "50",
        "--settle-timeout",
        "0.5",
        "--timeout",
        "2",
        "--delay",
        "0",
        "--max-seconds",
        "60",
    ]
    proc = await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        for _ in range(1500):
            if (out / "ui.sqlite3").exists():
                try:
                    with sqlite3.connect(out / "ui.sqlite3") as db:
                        if (
                            db.execute("SELECT count(*) FROM entries WHERE kind='transition'").fetchone()[0]
                            > 0
                        ):
                            proc.kill()
                            break
                except sqlite3.OperationalError:
                    pass
            if proc.returncode is not None:
                pytest.fail("CLI exited before interruption")
            await asyncio.sleep(0.01)
        else:
            pytest.fail("No committed browser branch")
        await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.communicate()
    with sqlite3.connect(out / "ui.sqlite3") as db:
        saved = {k for (k,) in db.execute("SELECT key FROM entries WHERE kind='state'")}
    # Match CLI defaults for capture policy; only execution limits may change.
    from magic_scraper.explore import ExploreRequest

    req = ExploreRequest(
        url=base + "/durable-many",
        browser="chromium",
        allow_private=True,
        respect_robots=False,
        static_discovery=False,
        max_action_depth=1,
        max_states=30,
        max_actions=100,
        max_requests=300,
        settle_ms=50,
        settle_timeout=0.5,
        timeout=2,
        delay=0,
        max_seconds=60,
    )
    result, report = await finish(req, out)
    assert saved <= {s["id"] for s in report["ui"]["states"]}
    assert (
        result["ui_states"] == 21
        and len([t for t in report["ui"]["transitions"] if t["status"] == "observed"]) == 20
    )


async def test_profile_identity_and_own_cookie_revisions_resume(ui_site, tmp_path):
    base, _, _ = ui_site
    profiles = tmp_path / "profiles"
    lease = ProfileLease("fixture", profiles, create=True)
    lease.data = {
        "schema_version": 1,
        "id": "ui-profile",
        "revision": 0,
        "origins": [origin(base)],
        "expires_at": time.time() + 3600,
        "storage": {"cookies": [], "origins": []},
        "headers": {},
    }
    lease.dirty = True
    lease.close()
    req = policy(
        base + "/selects",
        access_profile="fixture",
        profiles_dir=str(profiles),
        max_states=100,
        max_action_depth=2,
        max_branches_per_run=1,
    )
    out = tmp_path / "ui"
    first, _ = await explore(req, out)
    assert first["ui_pending_branches"]
    result, _ = await finish(req, out)
    assert result["ui_frontier_status"] == "exhausted"
    lease = ProfileLease("fixture", profiles)
    lease.data["id"] = "different-user"
    # A replacement identity cannot retain the previous identity's sealed credentials.
    lease.data.pop("access_bindings", None)
    lease.data.pop("api_verification", None)
    lease.dirty = True
    lease.close()
    with pytest.raises(ValueError, match="identity changed"):
        await explore(req, out)


async def test_private_replay_values_stay_redacted_in_exports(ui_site, tmp_path, monkeypatch):
    base, _, _ = ui_site
    marker = "PRIVATE_FIXTURE_MARKER"
    monkeypatch.setitem(
        PAGES, "/private-link", f'<a target="_blank" href="/linked?token={marker}">View records</a>'
    )
    req = policy(base + "/private-link", max_states=20, max_action_depth=1, max_branches_per_run=1)
    out = tmp_path / "ui"
    await finish(req, out)
    result, _ = await explore(req, out)
    assert result["ui_frontier_status"] == "exhausted"
    for path in out.rglob("*"):
        if path.suffix in (".json", ".jsonl", ".html"):
            assert marker not in path.read_text(), path
    assert (out / "ui.sqlite3").stat().st_mode & 0o077 == 0


async def test_deadline_returns_inflight_branch_to_pending(ui_site, tmp_path, monkeypatch):
    base, _, _ = ui_site
    out = tmp_path / "ui"
    req = policy(base + "/tabs", max_action_depth=1, max_states=20, max_actions=0)
    await explore(req, out)
    from magic_scraper.explore_durable import DurableExplorer

    original = DurableExplorer.perform

    async def slow(self, *args, **kwargs):
        await asyncio.sleep(10)
        return await original(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(DurableExplorer, "perform", slow)
        stopped, report = await explore(req.model_copy(update={"max_actions": 30, "max_seconds": 1}), out)
        assert stopped["ui_pending_branches"] and not stopped["ui_failed_branches"]
        assert report["ui"]["stop_reason"] == "run_time_budget"
    assert (await finish(req.model_copy(update={"max_actions": 30}), out))[0][
        "ui_frontier_status"
    ] == "exhausted"


async def test_depth_boundary_actions_do_not_consume_eligible_branch_capacity(ui_site, tmp_path):
    base, _, _ = ui_site
    result, report = await finish(
        policy(base + "/many", max_states=30, max_branches=20, max_action_depth=1), tmp_path / "ui"
    )
    assert result["ui_frontier_status"] == "exhausted" and result["ui_states"] == 21
    assert len([t for t in report["ui"]["transitions"] if t["status"] == "observed"]) == 20
    assert any(d["reason"] == "action_depth_limit" for d in report["ui"]["deferred"])
    assert not any(d["reason"] == "opportunity_limit" for d in report["ui"]["deferred"])
