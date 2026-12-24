# ruff: noqa: F401, F811
"""Expired access does not discard verified local data or authorize new requests."""

import hashlib
import json
import sqlite3
import time
import tracemalloc
from contextlib import closing

import pytest
from filelock import FileLock

from test_harvest import api, request
from test_operation_sessions import new_profile, scoped_site, prepare_request
from test_arcgis import arcgis_site, request as arcgis_request
from test_socrata import soda_site, request as soda_request
from test_tableau import tableau_site, request as tableau_request
from magic_scraper.harvest import harvest
from magic_scraper.sessions import ProfileLease, prepare_session
from magic_scraper.batch import harvest_batch
from magic_scraper.batch_spec import BatchManifest, BatchRequest


def profile_request(base, tmp_path, **kw):
    with closing(new_profile(tmp_path, base=base)):
        pass
    return request(
        base + "/offset?offset=0", access_profile="fixture", profiles_dir=str(tmp_path / "profiles"), **kw
    )


def expire(tmp_path):
    with closing(ProfileLease("fixture", tmp_path / "profiles", allow_expired=True)) as lease:
        lease.data["expires_at"] = time.time() - 1
        lease.dirty = True
    path = tmp_path / "profiles/fixture.json"
    return path, path.read_bytes()


async def test_completed_replay_has_no_http_client_or_profile_mutation(api, tmp_path, monkeypatch):
    base, state = api
    state["total"] = 10003
    req = profile_request(base, tmp_path)
    out = tmp_path / "job"
    first = await harvest(req, out)
    path, saved = expire(tmp_path)
    before = list(state["hits"])

    def forbidden(*args, **kwargs):
        raise AssertionError("Local replay created an HTTP client")

    monkeypatch.setattr("httpx.AsyncClient", forbidden)
    replay = await harvest(req, out)
    assert replay["status"] == "complete" and replay["records"] == 10003
    assert replay["metrics"]["requests"] == replay["pages_this_run"] == 0
    assert replay["metrics"]["engines"] == ["verified_checkpoint"]
    assert not replay["metrics"]["access_profile"]["http_access_verified"]
    assert replay["artifacts"]["dataset"] == first["artifacts"]["dataset"]
    assert state["hits"] == before and path.read_bytes() == saved


@pytest.mark.parametrize("case", ["fresh", "partial", "retry_failed"])
async def test_expired_profile_cannot_start_or_continue_network_work(api, tmp_path, case):
    base, state = api
    req = profile_request(base, tmp_path, max_pages=1)
    out = tmp_path / "job"
    if case != "fresh":
        first = await harvest(req, out)
        assert first["status"] == "partial"
        if case == "retry_failed":
            with sqlite3.connect(out / "job.sqlite3") as db:
                value = json.loads(db.execute("SELECT value FROM meta WHERE key='state'").fetchone()[0])
                value.update(status="failed", reason="fetch:authentication_required")
                db.execute("UPDATE meta SET value=? WHERE key='state'", (json.dumps(value),))
            req.retry_failed = True
    path, saved = expire(tmp_path)
    before = list(state["hits"])
    with pytest.raises(ValueError, match="Access profile expired"):
        await harvest(req, out)
    assert state["hits"] == before and path.read_bytes() == saved
    if case == "fresh":
        assert not out.exists()


@pytest.mark.parametrize(
    "damage",
    [
        "record",
        "page_hash",
        "page_count",
        "ordinal",
        "orphan",
        "duplicate_count",
        "dataset",
        "identity",
        "recipe",
    ],
)
async def test_expired_replay_rejects_changed_local_evidence(api, tmp_path, damage):
    base, state = api
    state["total"] = 7
    req = profile_request(base, tmp_path)
    out = tmp_path / "job"
    await harvest(req, out)
    profile, _ = expire(tmp_path)
    if damage == "identity":
        value = json.loads(profile.read_text())
        value["id"] = "different-profile"
        profile.write_text(json.dumps(value))
    elif damage == "recipe":
        req.recipe.url += "&category=changed"
    elif damage == "dataset":
        (out / "records.jsonl").write_bytes(b"changed\n")
    else:
        with sqlite3.connect(out / "job.sqlite3") as db:
            if damage == "record":
                db.execute("UPDATE records SET body='{}' WHERE ordinal=1")
            elif damage == "page_hash":
                db.execute("UPDATE pages SET rows_hash=? WHERE number=1", ("0" * 64,))
            elif damage == "ordinal":
                db.execute("UPDATE records SET ordinal=100 WHERE ordinal=1")
            elif damage == "orphan":
                db.execute("UPDATE records SET page=100 WHERE ordinal=1")
            else:
                value = json.loads(db.execute("SELECT value FROM meta WHERE key='state'").fetchone()[0])
                value["page_count" if damage == "page_count" else "duplicates"] += 1
                db.execute("UPDATE meta SET value=? WHERE key='state'", (json.dumps(value),))
    before = list(state["hits"])
    with pytest.raises(ValueError):
        await harvest(req, out)
    assert state["hits"] == before


async def test_expired_replay_preserves_single_writer_lock(api, tmp_path):
    base, state = api
    state["total"] = 7
    req = profile_request(base, tmp_path)
    out = tmp_path / "job"
    await harvest(req, out)
    path, saved = expire(tmp_path)
    with FileLock(out / "job.lock", timeout=0):
        result = await harvest(req, out)
        assert result["status"] == "busy"
    assert path.read_bytes() == saved
    # The first attempt released its profile even though the job was busy.
    assert (await harvest(req, out))["status"] == "complete"


@pytest.mark.parametrize("mixed", [False, True])
async def test_batch_retains_completed_partitions_without_refreshing_expired_profile(api, tmp_path, mixed):
    base, state = api
    state["total"] = 7
    child = profile_request(base, tmp_path)
    manifest = BatchManifest(
        partitions=[dict(recipe=dict(url=base + "/offset?offset=0&category=" + c)) for c in ["a", "b"]]
    )
    options = child.model_dump(exclude={"recipe"})
    req = BatchRequest(manifest=manifest, collection=options, max_partitions_per_run=1 if mixed else 10)
    out = tmp_path / "batch"
    first = await harvest_batch(req, out)
    path, saved = expire(tmp_path)
    before = list(state["hits"])
    req.max_partitions_per_run = 10
    result = await harvest_batch(req, out)
    assert result["status"] == ("partial" if mixed else "complete")
    assert result["metrics"]["requests"] == result["metrics"]["partitions_attempted"] == 0
    assert result["artifacts"]["dataset"]["sha256"] == first["artifacts"]["dataset"]["sha256"]
    assert result["completed_partitions"] == (1 if mixed else 2)
    if mixed:
        assert any(d["reason"] == "access:profile_expired" for d in result["deferred"])
    assert state["hits"] == before and path.read_bytes() == saved


@pytest.mark.parametrize(
    "endpoint,expected", [("short", "incomplete"), ("conflict", "failed"), ("duplicates", "complete")]
)
async def test_terminal_prefixes_and_duplicate_pages_remain_faithful(api, tmp_path, endpoint, expected):
    base, state = api
    state["total"] = 401
    req = profile_request(base, tmp_path)
    req.recipe.url = base + "/" + endpoint + "?offset=0"
    req.recipe.key_paths = ["/id"]
    if endpoint in {"short", "duplicates"}:
        req.recipe.pagination = "next"
        req.recipe.next_path = "/next"
        req.recipe.page_param = "offset"
    out = tmp_path / "job"
    first = await harvest(req, out)
    assert first["status"] == expected
    path, saved = expire(tmp_path)
    before = list(state["hits"])
    replay = await harvest(req, out)
    assert replay["status"] == expected and replay["reason"] == first["reason"]
    assert replay["artifacts"]["dataset"] == first["artifacts"]["dataset"]
    assert replay["duplicates"] == first["duplicates"]
    assert replay["metrics"]["requests"] == 0 and state["hits"] == before and path.read_bytes() == saved


async def test_empty_completed_collection_replays_with_expired_profile(api, tmp_path):
    base, state = api
    state["total"] = 0
    req = profile_request(base, tmp_path)
    out = tmp_path / "job"
    first = await harvest(req, out)
    expire(tmp_path)
    replay = await harvest(req, out)
    assert replay["status"] == "complete" and replay["records"] == 0 and replay["metrics"]["requests"] == 0
    assert replay["artifacts"]["dataset"] == first["artifacts"]["dataset"]


async def test_validation_deadline_can_increase_without_rebinding_or_network(api, tmp_path):
    base, state = api
    state["total"] = 10003
    req = profile_request(base, tmp_path)
    out = tmp_path / "job"
    first = await harvest(req, out)
    path, saved = expire(tmp_path)
    before = list(state["hits"])
    req.max_validation_seconds = 0.01
    with pytest.raises(ValueError, match="validation time"):
        await harvest(req, out)
    req.max_validation_seconds = 60
    replay = await harvest(req, out)
    assert replay["status"] == "complete" and replay["artifacts"]["dataset"] == first["artifacts"]["dataset"]
    assert state["hits"] == before and path.read_bytes() == saved


async def test_expired_local_validation_streams_large_records(api, tmp_path, record_property):
    base, state = api
    state.update(total=10003, large=True)
    req = profile_request(base, tmp_path)
    out = tmp_path / "job"
    first = await harvest(req, out)
    assert first["status"] == "complete"
    expire(tmp_path)
    tracemalloc.start()
    try:
        replay = await harvest(req, out)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert replay["status"] == "complete" and replay["metrics"]["requests"] == 0
    assert replay["artifacts"]["dataset"] == first["artifacts"]["dataset"]
    assert peak < 12 * 1024**2
    record_property("expired_replay_peak_python_bytes", peak)
    record_property("expired_replay_dataset_bytes", replay["artifacts"]["dataset"]["bytes"])


async def test_missing_export_is_reconstructed_from_verified_records(api, tmp_path):
    base, state = api
    state["total"] = 7
    req = profile_request(base, tmp_path)
    out = tmp_path / "job"
    first = await harvest(req, out)
    expire(tmp_path)
    (out / "records.jsonl").unlink()
    replay = await harvest(req, out)
    assert replay["artifacts"]["dataset"] == first["artifacts"]["dataset"]
    assert replay["metrics"]["requests"] == 0


@pytest.mark.parametrize("expired", [False, True])
async def test_batch_revision_and_retry_preserve_unrelated_scoped_restrictions(api, tmp_path, expired):
    base, state = api
    state["total"] = 7
    child = profile_request(base, tmp_path)
    req = BatchRequest(
        manifest={"partitions": [{"recipe": child.recipe.model_dump()}]},
        collection=child.model_dump(exclude={"recipe"}),
    )
    out = tmp_path / "batch"
    await harvest_batch(req, out)
    blocked = {base: {"routes": {"/unrelated": {"kind": "forbidden"}}, "retry_at": 0}}
    with sqlite3.connect(out / "batch.sqlite3") as db:
        db.execute("UPDATE meta SET value=? WHERE key='access'", (json.dumps(blocked),))
    with closing(ProfileLease("fixture", tmp_path / "profiles")) as p:
        p.data["revision"] += 1
        p.dirty = True
    if expired:
        expire(tmp_path)
    req.collection.retry_failed = True
    replay = await harvest_batch(req, out)
    assert replay["status"] == "complete"
    with sqlite3.connect(out / "batch.sqlite3") as db:
        assert json.loads(db.execute("SELECT value FROM meta WHERE key='access'").fetchone()[0]) == blocked


async def test_expired_batch_still_uses_declared_verified_renewal(scoped_site, tmp_path):
    base, state = scoped_site
    prep = prepare_request(base, tmp_path)
    await prepare_session(prep)
    expire(tmp_path)
    child = request(
        base + "/api/a?offset=0&limit=100",
        recipe={"row_path": "/items"},
        access_profile="fixture",
        profiles_dir=str(tmp_path / "profiles"),
        session_repair=prep,
    )
    req = BatchRequest(
        manifest={"partitions": [{"recipe": child.recipe.model_dump()}]},
        collection=child.model_dump(exclude={"recipe"}),
    )
    replay = await harvest_batch(req, tmp_path / "batch")
    assert replay["status"] == "complete" and replay["metrics"]["requests"] > 0
    assert state["hits"]["/prepare"] == 2
    path = next((tmp_path / "batch/jobs").glob("*/session-repair.json"))
    assert json.loads(path.read_text())["attempts"][0]["status"] == "verified"


@pytest.mark.parametrize("kind", ["arcgis", "socrata", "tableau"])
async def test_native_collectors_replay_with_expired_profile(kind, request, tmp_path, monkeypatch):
    from urllib.parse import urlsplit

    fixture, make_request = {
        "arcgis": ("arcgis_site", arcgis_request),
        "socrata": ("soda_site", soda_request),
        "tableau": ("tableau_site", tableau_request),
    }[kind]
    base, state = request.getfixturevalue(fixture)
    parsed = urlsplit(base)
    with closing(new_profile(tmp_path, base=f"{parsed.scheme}://{parsed.netloc}")):
        pass
    req = make_request(base, access_profile="fixture", profiles_dir=str(tmp_path / "profiles"))
    out = tmp_path / "job"
    first = await harvest(req, out)
    assert first["status"] == "complete" and first["records"] == 2507
    path, saved = expire(tmp_path)
    before = list(state["calls"])

    def forbidden(*args, **kwargs):
        raise AssertionError("Expired native replay created an HTTP client")

    monkeypatch.setattr("httpx.AsyncClient", forbidden)
    replay = await harvest(req, out)
    assert replay["status"] == "complete" and replay["metrics"]["requests"] == 0
    assert replay["artifacts"]["dataset"] == first["artifacts"]["dataset"]
    assert state["calls"] == before and path.read_bytes() == saved
