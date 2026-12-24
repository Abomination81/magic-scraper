# ruff: noqa: F401, F811
"""Fault injection at atomic promotion boundaries and resealed state corruption."""

import copy
import json
import sqlite3
from contextlib import closing

import pytest

from browser_content_fixture import content_auth_site
from test_browser_renewal import preparation, request
from magic_scraper.explore import explore
from magic_scraper.explore_durable import DurableExplorer
from magic_scraper.sessions import ProfileLease, prepare_session


class Interruption(BaseException):
    pass


@pytest.mark.parametrize("phase", ["before_prepare", "after_promotion"])
async def test_interrupted_renewal_resumes_without_losing_attempt(
    content_auth_site, tmp_path, monkeypatch, phase
):
    import magic_scraper.browser_repair as repair

    base, state = content_auth_site
    profiles, out = tmp_path / "profiles", tmp_path / "ui"
    await prepare_session(preparation(base, profiles))
    req = request(base, profiles)
    state["epoch"] = 1
    if phase == "before_prepare":
        original = DurableExplorer.persist

        def persist(e):
            original(e)
            if e.renewal.state["attempts"] and e.renewal.state["attempts"][-1]["status"] == "started":
                raise Interruption()

        monkeypatch.setattr(DurableExplorer, "persist", persist)
    else:

        def interrupt(_):
            raise Interruption()

        monkeypatch.setattr(repair, "repair_transport", interrupt)
    with pytest.raises(Interruption):
        await explore(req, out)
    monkeypatch.undo()
    with sqlite3.connect(out / "ui.sqlite3") as db:
        retained = json.loads(
            db.execute("SELECT body FROM entries WHERE kind='browser_renewal'").fetchone()[0]
        )
    assert len(retained["attempts"]) == 1 and retained["attempts"][0]["status"] == "started"
    starts = state["hits"]["/start"]
    result, report = await explore(req, out)
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    attempts = result["browser_renewal"]["attempts"]
    if phase == "before_prepare":
        assert len(attempts) == 2 and attempts[0]["status"] == "interrupted"
        assert attempts[0]["estimated_cost"] and state["hits"]["/start"] == starts + 1
        assert report["ui"]["totals"]["requests"] >= attempts[0]["reserved"]["requests"]
    else:
        assert len(attempts) == 1 and attempts[0]["recovered"]
        assert attempts[0]["status"] == "verified" and state["hits"]["/start"] == starts
        # Reserved worst-case preparation cost is replaced by atomically saved actual cost.
        assert report["ui"]["totals"]["requests"] == sum(state["hits"].values()) - 2


def reseal(out, change):
    from magic_scraper.batch_spec import digest
    from magic_scraper.recipes import canonical
    from magic_scraper.ui_checkpoint import manifest

    with sqlite3.connect(out / "ui.sqlite3") as db:
        raw = json.loads(db.execute("SELECT body FROM entries WHERE kind='browser_renewal'").fetchone()[0])
        change(raw)
        body = canonical(raw)
        db.execute(
            "UPDATE entries SET body=?,hash=?,bytes=? WHERE kind='browser_renewal'",
            (body, digest(body), len(body.encode())),
        )
        marks = {(k, v): (h, n) for k, v, h, n in db.execute("SELECT kind,key,hash,bytes FROM entries")}
        db.execute("UPDATE meta SET value=? WHERE key='manifest'", (canonical(manifest(marks)),))
        db.execute(
            "UPDATE meta SET value=? WHERE key='bytes'", (canonical(sum(v[1] for v in marks.values())),)
        )


@pytest.mark.parametrize(
    "damage", ["context", "classification", "target", "grant", "accounting", "attempt_limit"]
)
async def test_resealed_renewal_corruption_rejected_without_io(content_auth_site, tmp_path, damage):
    from magic_scraper.credentials import fingerprint

    base, state = content_auth_site
    profiles, out = tmp_path / "profiles", tmp_path / "ui"
    await prepare_session(preparation(base, profiles))
    req = request(base, profiles, max_session_repairs=0)
    state["epoch"] = 1
    await explore(req, out)

    def corrupt(r):
        target = next(iter(r["targets"].values()))
        if damage == "context":
            target["issues"][0]["contexts"] = ["0" * 32]
        elif damage == "classification":
            target["issues"][0]["classification"] = "forbidden"
        elif damage == "target":
            target["key"] = "foreign"
        elif damage == "grant":
            r["grants"][target["key"]] = dict(attempt=0, target=target["id"])
        else:
            item = dict(
                id="1" * 32,
                status="started",
                at=1.0,
                profile_identity="wrong",
                before_revision=1,
                reserved=dict(requests=-1, response_bytes=1024),
                targets=[],
            )
            r["attempts"] = [copy.deepcopy(item) for _ in range(4 if damage == "attempt_limit" else 1)]
        target["id"] = fingerprint({k: v for k, v in target.items() if k != "id"})

    reseal(out, corrupt)
    hits = dict(state["hits"])
    with pytest.raises(ValueError, match="renewal"):
        await explore(req, out)
    assert hits == dict(state["hits"])
    with closing(ProfileLease("renewal", profiles)):
        pass  # Invalid checkpoints must release the profile lock.


async def test_revoked_grant_requires_new_verification_before_replay(
    content_auth_site, tmp_path, monkeypatch
):
    from magic_scraper.browser_repair import BrowserRenewal
    from magic_scraper.access import AccessController

    base, state = content_auth_site
    profiles, out = tmp_path / "profiles", tmp_path / "ui"
    await prepare_session(preparation(base, profiles))
    req = request(base, profiles)
    state["epoch"] = 1
    original = BrowserRenewal.grant

    def stop_after_verified(self, ordinal, attempt):
        original(self, ordinal, attempt)
        self.e.request.max_actions = self.e.actions_executed

    monkeypatch.setattr(BrowserRenewal, "grant", stop_after_verified)
    result, report = await explore(req, out)
    assert report["ui"]["stop_reason"] == "action_budget"
    assert result["browser_renewal"]["replay_grants"]
    monkeypatch.undo()
    with closing(ProfileLease("renewal", profiles)) as lease:
        access = AccessController(lease.data["access"])
        access.observe(
            base + "/export.csv",
            "authentication_required",
            operation=lease.operation_key(base + "/export.csv"),
        )
        lease.data["access"] = access.states
        lease.dirty = True
    starts = state["hits"]["/start"]
    req.max_actions = 100
    result, report = await explore(req, out)
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    assert len(result["browser_renewal"]["attempts"]) == 2 and state["hits"]["/start"] == starts + 1
