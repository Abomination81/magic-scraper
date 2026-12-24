# ruff: noqa: F401, F811
"""Expired native artifacts retain their identities, proofs and pending work."""

import hashlib
import json
import sqlite3
import time
import tracemalloc
from contextlib import closing
from pathlib import Path

import pytest
from filelock import FileLock

from test_downloads import server, req, BLOCK
from test_hub import hub_site, request as hub_request
from test_hub_access import prep, scoped_request, assert_payloads
from test_operation_sessions import new_profile
from test_arcgis_associated import associated_site, related_site, seed
from test_graph_attachments import graph_source
from test_native_access import options as native_options
from magic_scraper.attachments import AttachmentRequest, harvest_attachments
from magic_scraper.downloads import download, DownloadRequest, CHUNK
from magic_scraper.hub import harvest_hub
from magic_scraper.file_batch import FileItem
from magic_scraper.sessions import ProfileLease, prepare_session


def expire(root, name="fixture"):
    with closing(ProfileLease(name, root / "profiles", allow_expired=True)) as p:
        p.data["expires_at"] = time.time() - 1
        p.dirty = True
    path = root / "profiles" / (name + ".json")
    return path, path.read_bytes()


def no_client(*args, **kwargs):
    raise AssertionError("Local replay constructed an HTTP client")


def direct_request(base, root, **kw):
    with closing(new_profile(root, base=base)):
        pass
    return req(base + "/file", access_profile="fixture", profiles_dir=str(root / "profiles"), **kw)


@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize("finalizing", [False, True])
async def test_expired_individual_download_replays_without_client(
    server, tmp_path, monkeypatch, empty, finalizing
):
    base, state = server
    if empty:
        state["data"] = b""
    request = direct_request(base, tmp_path, expected_sha256=hashlib.sha256(state["data"]).hexdigest())
    out = tmp_path / "data.bin"
    first = await download(request, out)
    assert first["status"] == "complete"
    if finalizing:
        receipt = out.with_name(out.name + ".download.json")
        value = json.loads(receipt.read_text())
        value["status"] = "finalizing"
        receipt.write_text(json.dumps(value))
    profile, saved = expire(tmp_path)
    before = list(state["requests"])
    monkeypatch.setattr("httpx.AsyncClient", no_client)
    result = await download(request, out)
    assert result["status"] == "complete" and result["sha256"] == first["sha256"]
    assert result["requests_this_run"] == result["bytes_written_this_run"] == 0
    assert result["local_replay"] and result["verification_scope"] == "saved_artifacts_only"
    assert out.read_bytes() == state["data"] and profile.read_bytes() == saved and state["requests"] == before


@pytest.mark.parametrize("partial", [False, True])
async def test_expired_download_leaves_fresh_and_partial_work_untouched(server, tmp_path, partial):
    base, state = server
    request = direct_request(base, tmp_path, transfer_budget=2 * CHUNK)
    out = tmp_path / "job/data.bin"
    if partial:
        assert (await download(request, out))["status"] == "partial"
    stable = {p: p.read_bytes() for p in out.parent.glob("*") if not p.name.endswith(".lock")}
    profile, saved = expire(tmp_path)
    before = list(state["requests"])
    with pytest.raises(ValueError, match="Access profile expired"):
        await download(request, out)
    assert all(p.read_bytes() == b for p, b in stable.items())
    assert profile.read_bytes() == saved and state["requests"] == before
    if not partial:
        assert not out.parent.exists()
    with closing(ProfileLease("fixture", tmp_path / "profiles", allow_expired=True)) as p:
        p.data["expires_at"] += 3600
        p.dirty = True
    request.transfer_budget = 10 * 1024**2
    assert (await download(request, out))["status"] == "complete"


@pytest.mark.parametrize(
    "damage", ["bytes", "receipt", "url", "identity", "expected", "missing", "symlink", "replace_during_read"]
)
async def test_expired_direct_replay_rejects_changed_evidence(server, tmp_path, damage, monkeypatch):
    base, state = server
    request = direct_request(base, tmp_path)
    out = tmp_path / "data.bin"
    await download(request, out)
    profile, _ = expire(tmp_path)
    if damage == "bytes":
        out.write_bytes(b"changed")
    elif damage == "receipt":
        p = out.with_name(out.name + ".download.json")
        value = json.loads(p.read_text())
        value["prefix_sha256"] = "0" * 64
        p.write_text(json.dumps(value))
    elif damage == "url":
        request.url += "?different=1"
    elif damage == "identity":
        value = json.loads(profile.read_text())
        value["id"] = "different"
        profile.write_text(json.dumps(value))
    elif damage == "expected":
        request.expected_sha256 = "0" * 64
    elif damage == "missing":
        out.unlink()
    elif damage == "symlink":
        other = out.with_name("target.bin")
        out.rename(other)
        out.symlink_to(other)
    else:
        import magic_scraper.downloads as module

        original_hash = module.hash_file

        def changed_after_hash(path, **kwargs):
            digest = original_hash(path, **kwargs)
            replacement = out.with_name("replacement.bin")
            replacement.write_bytes(b"X" * out.stat().st_size)
            replacement.replace(out)
            return digest

        monkeypatch.setattr(module, "hash_file", changed_after_hash)
    before = list(state["requests"])
    with pytest.raises(ValueError):
        await download(request, out)
    assert state["requests"] == before


async def test_expired_direct_lock_releases_profile(server, tmp_path):
    base, state = server
    request = direct_request(base, tmp_path)
    out = tmp_path / "data.bin"
    await download(request, out)
    profile, saved = expire(tmp_path)
    with FileLock(str(out) + ".lock", timeout=0):
        assert (await download(request, out))["status"] == "busy"
    assert (await download(request, out))["status"] == "complete" and profile.read_bytes() == saved


async def test_large_direct_replay_bounds_memory_and_validation_time(server, tmp_path, record_property):
    base, state = server
    state["data"] = BLOCK * 1024
    request = direct_request(base, tmp_path)
    out = tmp_path / "data.bin"
    first = await download(request, out)
    assert first["status"] == "complete" and first["bytes"] == 64 * 1024**2
    profile, saved = expire(tmp_path)
    before = list(state["requests"])
    receipt = out.with_name(out.name + ".download.json").read_bytes()
    request.max_validation_seconds = 0.01
    with pytest.raises(ValueError, match="validation time"):
        await download(request, out)
    assert out.with_name(out.name + ".download.json").read_bytes() == receipt
    request.max_validation_seconds = 60
    tracemalloc.start()
    try:
        result = await download(request, out)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result["status"] == "complete" and result["sha256"] == first["sha256"]
    assert peak < 4 * 1024**2
    assert state["requests"] == before and profile.read_bytes() == saved
    record_property("native_replay_peak_python_bytes", peak)
    record_property("native_replay_file_bytes", first["bytes"])


async def completed_hub(base, state, root, **kw):
    state["auth"] = True
    prepared = await prepare_session(prep(base, root))
    request = scoped_request(base, state, root, access_binding=prepared["probes"][0]["access_binding"], **kw)
    out = root / "hub"
    result = await harvest_hub(request, out)
    return request, out, result


@pytest.mark.parametrize("scoped", [True, False])
async def test_expired_completed_hub_keeps_pinned_inventory_and_grants(
    hub_site, tmp_path, monkeypatch, scoped
):
    base, state = hub_site
    if scoped:
        request, out, first = await completed_hub(base, state, tmp_path)
        name = "hub"
        assert_payloads(first, state)
    else:
        with closing(new_profile(tmp_path, base=base, policy="legacy_origin")):
            pass
        name = "fixture"
        request = hub_request(base, state, access_profile=name, profiles_dir=str(tmp_path / "profiles"))
        out = tmp_path / "hub"
        first = await harvest_hub(request, out)
    assert first["accepted"] and first["selected_files"] == 4
    profile, saved = expire(tmp_path, name)
    stable = {
        p: p.read_bytes()
        for p in [out / "manifest.jsonl", out / "inventory.jsonl", out / "content-verification.jsonl"]
    }
    before = (list(state["calls"]), list(state["cdn_calls"]))
    monkeypatch.setattr("httpx.AsyncClient", no_client)
    result = await harvest_hub(request, out)
    assert result["accepted"] and result["requests_this_run"] == result["pages_this_run"] == 0
    assert result["local_replay"] and result["commit"] == first["commit"]
    assert all(p.read_bytes() == b for p, b in stable.items())
    assert profile.read_bytes() == saved and before == (state["calls"], state["cdn_calls"])


@pytest.mark.parametrize(
    "damage",
    [
        "payload",
        "missing",
        "inventory",
        "commit",
        "selection",
        "manifest",
        "signing_key",
        "changed_signing_key",
        "binding",
    ],
)
async def test_expired_hub_rejects_changed_contracts(hub_site, tmp_path, damage):
    base, state = hub_site
    request, out, first = await completed_hub(base, state, tmp_path)
    assert first["accepted"]
    profile, _ = expire(tmp_path, "hub")
    if damage in {"payload", "missing"}:
        p = next((out / "downloads/files").glob("*.bin"))
        if damage == "payload":
            p.write_bytes(b"corrupt")
        else:
            p.unlink()
    elif damage == "inventory":
        with sqlite3.connect(out / "hub.sqlite3") as db:
            db.execute("UPDATE entries SET body='{}' WHERE phase='initial'")
    elif damage == "commit":
        with sqlite3.connect(out / "hub.sqlite3") as db:
            db.execute("UPDATE meta SET value=? WHERE key='commit'", (json.dumps("f" * 40),))
    elif damage == "selection":
        request.include = ["README.md"]
    elif damage == "manifest":
        with (out / "manifest.jsonl").open("a") as stream:
            stream.write("\n")
    elif damage in {"signing_key", "changed_signing_key"}:
        with closing(ProfileLease("hub", tmp_path / "profiles", allow_expired=True)) as p:
            if damage == "signing_key":
                p.data.pop("native_file_signing_key")
            else:
                p.data["native_file_signing_key"] = "1" * 64
            p.dirty = True
    else:
        request.access_binding = "0" * 64
    saved = profile.read_bytes()
    manifest_before = (out / "manifest.jsonl").read_bytes()
    before = (list(state["calls"]), list(state["cdn_calls"]))
    with pytest.raises(ValueError):
        await harvest_hub(request, out)
    assert (out / "manifest.jsonl").read_bytes() == manifest_before
    assert profile.read_bytes() == saved and before == (state["calls"], state["cdn_calls"])


async def test_expired_hub_rebuilds_missing_manifest_from_sealed_inventory(hub_site, tmp_path):
    base, state = hub_site
    request, out, first = await completed_hub(base, state, tmp_path)
    path = out / "manifest.jsonl"
    saved = path.read_bytes()
    path.unlink()
    expire(tmp_path, "hub")
    result = await harvest_hub(request, out)
    assert result["accepted"] and result["requests_this_run"] == 0 and path.read_bytes() == saved


@pytest.mark.parametrize("phase", ["fresh", "inventory", "files"])
async def test_expired_partial_hub_preserves_work_and_verified_renewal(hub_site, tmp_path, phase):
    base, state = hub_site
    state["auth"] = True
    prepared = await prepare_session(prep(base, tmp_path))
    request = scoped_request(
        base,
        state,
        tmp_path,
        access_binding=prepared["probes"][0]["access_binding"],
        max_pages_per_run=1 if phase == "inventory" else 100,
        max_files_per_run=1 if phase == "files" else 100,
    )
    out = tmp_path / "hub"
    if phase != "fresh":
        assert not (await harvest_hub(request, out))["accepted"]
    stable = {p: p.read_bytes() for p in (out / "downloads/files").glob("*.bin")}
    profile, saved = expire(tmp_path, "hub")
    before = (list(state["calls"]), list(state["cdn_calls"]))
    with pytest.raises(ValueError, match="Access profile expired"):
        await harvest_hub(request, out)
    assert profile.read_bytes() == saved and before == (state["calls"], state["cdn_calls"])
    assert all(p.read_bytes() == b for p, b in stable.items())
    request.session_repair = prep(base, tmp_path)
    request.max_pages_per_run = request.max_files_per_run = 100
    result = await harvest_hub(request, out)
    assert result["accepted"] and len(result["session_repairs"]) == 1
    assert result["session_repairs"][0]["status"] == "verified"
    assert all(p.read_bytes() == b for p, b in stable.items())


@pytest.mark.parametrize("corrupt", [False, True])
async def test_complete_local_hub_does_not_renew_revoked_network_access(
    hub_site, tmp_path, monkeypatch, corrupt
):
    base, state = hub_site
    request, out, first = await completed_hub(base, state, tmp_path)
    if corrupt:
        item = next(
            FileItem.model_validate(json.loads(line))
            for line in (out / "manifest.jsonl").read_text().splitlines()
            if json.loads(line)["name"] == "README.md"
        )
        output = out / "downloads/files" / (item.id + ".bin")
        output.write_bytes(b"x" * output.stat().st_size)
        hashed = hashlib.sha256(output.read_bytes()).hexdigest()
        path = output.with_name(output.name + ".download.json")
        value = json.loads(path.read_text())
        value["sha256"] = value["prefix_sha256"] = hashed
        path.write_text(json.dumps(value))
        with sqlite3.connect(out / "downloads/files.sqlite3") as db:
            value = json.loads(db.execute("SELECT result FROM tasks WHERE id=?", (item.id,)).fetchone()[0])
            value["sha256"] = hashed
            db.execute("UPDATE tasks SET result=? WHERE id=?", (json.dumps(value), item.id))
    with closing(ProfileLease("hub", tmp_path / "profiles")) as p:
        p.data["access"] = {base: {"operations": {request.access_binding: {"kind": "forbidden"}}}}
        p.data["revision"] += 1
        p.dirty = True
    profile, saved = expire(tmp_path, "hub")
    request.session_repair = prep(base, tmp_path)
    before = (list(state["calls"]), list(state["cdn_calls"]))
    monkeypatch.setattr("httpx.AsyncClient", no_client)
    result = await harvest_hub(request, out)
    assert (
        result["accepted"] is (not corrupt)
        and result["session_repairs"] == []
        and result["requests_this_run"] == 0
    )
    if corrupt:
        assert result["status"] == "checksum_mismatch"
    assert (
        result["access"]["origin_states"][base]["operations"][request.access_binding]["kind"] == "forbidden"
    )
    assert profile.read_bytes() == saved and before == (state["calls"], state["cdn_calls"])


@pytest.mark.parametrize(
    "path,damage",
    [("README.md", "none"), ("data/one.bin", "none"), ("README.md", "forged_hash"), ("README.md", "grant")],
)
async def test_native_individual_replay_verifies_grants_and_original_git_hash(
    hub_site, tmp_path, path, damage
):
    base, state = hub_site
    request, out, first = await completed_hub(base, state, tmp_path)
    item = next(
        FileItem.model_validate(json.loads(line))
        for line in (out / "manifest.jsonl").read_text().splitlines()
        if json.loads(line)["name"] == path
    )
    output = out / "downloads/files" / (item.id + ".bin")
    direct = DownloadRequest(
        url=item.url,
        native_read=item.native_read,
        expected_sha256=item.expected_sha256,
        access_profile="hub",
        profiles_dir=str(tmp_path / "profiles"),
        allow_private=True,
    )
    if damage == "forged_hash":
        output.write_bytes(b"x" * output.stat().st_size)
        p = output.with_name(output.name + ".download.json")
        receipt = json.loads(p.read_text())
        receipt["prefix_sha256"] = receipt["sha256"] = hashlib.sha256(output.read_bytes()).hexdigest()
        p.write_text(json.dumps(receipt))
    elif damage == "grant":
        direct.native_read.seal = "0" * 64
    profile, saved = expire(tmp_path, "hub")
    before = (list(state["calls"]), list(state["cdn_calls"]))
    if damage != "none":
        with pytest.raises(ValueError, match="Git object|descriptor integrity"):
            await download(direct, output)
    else:
        result = await download(direct, output)
        assert result["status"] == "complete" and result["requests_this_run"] == 0
    assert profile.read_bytes() == saved and before == (state["calls"], state["cdn_calls"])


@pytest.mark.parametrize("graph", [False, True])
async def test_expired_arcgis_native_files_preserve_original_sealed_authority(
    associated_site, tmp_path, monkeypatch, graph
):
    base, state, _ = associated_site
    source = await graph_source(tmp_path, base, state) if graph else await seed(tmp_path, base, state, "form")
    request = AttachmentRequest(
        source_dir=str(source),
        **({"source_kind": "relations", "layer_url": base + "/FeatureServer/1"} if graph else {}),
        **native_options(tmp_path),
    )
    out = tmp_path / "attachments"
    first = await harvest_attachments(request, out)
    assert first["accepted"]
    items = [
        FileItem.model_validate(json.loads(line))
        for line in (out / "manifest.jsonl").read_text().splitlines()
    ]
    profile, saved = expire(tmp_path)
    before = list(state["calls"])
    monkeypatch.setattr("httpx.AsyncClient", no_client)
    for item in items:
        direct = DownloadRequest(
            url=item.url,
            native_read=item.native_read,
            expected_sha256=item.expected_sha256,
            **native_options(tmp_path),
        )
        output = out / "downloads/files" / (item.id + ".bin")
        original = output.read_bytes()
        result = await download(direct, output)
        assert result["status"] == "complete" and result["requests_this_run"] == 0
        assert output.read_bytes() == original
    assert profile.read_bytes() == saved and state["calls"] == before


async def test_expired_hub_validation_budget_and_lock_remain_effective(hub_site, tmp_path):
    base, state = hub_site
    raw = state["payloads"]["data/one.bin"] = BLOCK * 1024
    item = next(v for v in state["entries"] if v["path"] == "data/one.bin")
    item["size"] = item["lfs"]["size"] = len(raw)
    item["lfs"]["oid"] = hashlib.sha256(raw).hexdigest()
    request, out, first = await completed_hub(base, state, tmp_path)
    assert first["accepted"]
    profile, saved = expire(tmp_path, "hub")
    before = (list(state["calls"]), list(state["cdn_calls"]))
    with FileLock(out / "hub.lock", timeout=0):
        assert (await harvest_hub(request, out))["status"] == "busy"
    request.max_validation_seconds = 0.01
    with pytest.raises(ValueError, match="validation time"):
        await harvest_hub(request, out)
    request.max_validation_seconds = 60
    result = await harvest_hub(request, out)
    assert result["accepted"] and result["requests_this_run"] == 0
    assert profile.read_bytes() == saved and before == (state["calls"], state["cdn_calls"])


async def test_expired_hub_does_not_relabel_pending_file_tasks_as_complete(hub_site, tmp_path):
    base, state = hub_site
    request, out, first = await completed_hub(base, state, tmp_path)
    assert first["accepted"]
    with sqlite3.connect(out / "downloads/files.sqlite3") as db:
        db.execute("UPDATE tasks SET status='pending' WHERE id=(SELECT id FROM tasks LIMIT 1)")
    profile, saved = expire(tmp_path, "hub")
    before = (list(state["calls"]), list(state["cdn_calls"]))
    result = await harvest_hub(request, out)
    assert not result["accepted"] and result["status"] == "partial"
    assert result["batch"]["deferred"] == {"reason": "access:profile_expired", "files": 1}
    assert result["batch"]["files_attempted_this_run"] == result["requests_this_run"] == 0
    assert profile.read_bytes() == saved and before == (state["calls"], state["cdn_calls"])


async def test_expired_hub_preserves_explicit_empty_selection(hub_site, tmp_path):
    base, state = hub_site
    request, out, first = await completed_hub(
        base, state, tmp_path, include=["*.absent"], require_files=False
    )
    assert first["accepted"] and first["selected_files"] == 0
    profile, saved = expire(tmp_path, "hub")
    before = (list(state["calls"]), list(state["cdn_calls"]))
    result = await harvest_hub(request, out)
    assert result["accepted"] and result["selected_files"] == 0 and result["requests_this_run"] == 0
    assert profile.read_bytes() == saved and before == (state["calls"], state["cdn_calls"])
