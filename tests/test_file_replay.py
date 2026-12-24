# ruff: noqa: F401, F811
"""Expired file queues validate completed bytes without creating a transport."""

import hashlib
import json
from contextlib import closing
from pathlib import Path

import pytest

from test_file_batch import attachment_site, manifest, options
from test_operation_sessions import new_profile
from test_collection_replay import expire
from magic_scraper.file_batch import download_batch
from magic_scraper.sessions import ProfileLease


@pytest.mark.parametrize("mode", ["complete", "mixed", "fresh", "partial"])
async def test_expired_file_queue_keeps_local_files_and_defers_requests(
    attachment_site, tmp_path, monkeypatch, mode
):
    base, state = attachment_site
    with closing(new_profile(tmp_path, base=base)):
        pass
    m = manifest(
        tmp_path / "manifest.jsonl",
        [
            {"url": base + "/file/1", "expected_sha256": hashlib.sha256(state["data"][1]).hexdigest()},
            {"url": base + "/file/3"},
            {"url": base + "/file/1", "provenance": {"record": "duplicate association"}},
        ],
    )
    # Duplicate associations share the same transfer contract.
    lines = [json.loads(line) for line in m.read_text().splitlines()]
    lines[2]["expected_sha256"] = lines[0]["expected_sha256"]
    manifest(m, lines)
    opts = options(
        access_profile="fixture",
        profiles_dir=str(tmp_path / "profiles"),
        max_files_per_run=1 if mode in {"mixed", "partial"} else 10,
        max_file_bytes=1024 if mode == "partial" else 1024**2,
    )
    out = tmp_path / "queue"
    if mode != "fresh":
        first = await download_batch(m, out, opts)
        assert first["status"] == ("complete" if mode == "complete" else "partial")
    files = {str(p): p.read_bytes() for p in (out / "files").glob("*") if not p.name.endswith(".lock")}
    path, saved = expire(tmp_path)
    before = list(state["calls"])
    opts.max_file_bytes, opts.max_files_per_run = 1024**2, 10

    def forbidden(*args, **kwargs):
        raise AssertionError("Expired queue created an HTTP client")

    with monkeypatch.context() as patch:
        patch.setattr("httpx.AsyncClient", forbidden)
        replay = await download_batch(m, out, opts)
    assert replay["status"] == ("complete" if mode == "complete" else "partial")
    assert replay["requests_this_run"] == replay["files_attempted_this_run"] == 0
    assert replay["manifest"]["associations"] == 3 and replay["files"] == 2
    assert replay["deferred"] == (
        None
        if mode == "complete"
        else {"reason": "access:profile_expired", "files": 1 if mode == "mixed" else 2}
    )
    assert state["calls"] == before and path.read_bytes() == saved
    assert all(Path(p).read_bytes() == b for p, b in files.items())
    # Restoring a valid session resumes the existing queue without changing its contract.
    with closing(ProfileLease("fixture", tmp_path / "profiles", allow_expired=True)) as lease:
        lease.data["expires_at"] += 3600
        lease.dirty = True
    resumed = await download_batch(m, out, opts)
    assert resumed["status"] == "complete"


@pytest.mark.parametrize("damage", ["bytes", "missing", "identity", "manifest", "receipt"])
async def test_expired_file_replay_rejects_changed_evidence(attachment_site, tmp_path, damage):
    base, state = attachment_site
    with closing(new_profile(tmp_path, base=base)):
        pass
    m = manifest(tmp_path / "manifest.jsonl", [{"url": base + "/file/1"}])
    opts = options(access_profile="fixture", profiles_dir=str(tmp_path / "profiles"))
    out = tmp_path / "queue"
    await download_batch(m, out, opts)
    profile, _ = expire(tmp_path)
    path = next((out / "files").glob("*.bin"))
    if damage == "bytes":
        path.write_bytes(b"corrupt")
    elif damage == "missing":
        path.unlink()
    elif damage == "identity":
        value = json.loads(profile.read_text())
        value["id"] = "different-profile"
        profile.write_text(json.dumps(value))
    elif damage == "manifest":
        manifest(m, [{"url": base + "/file/3"}])
    else:
        receipt = path.with_name(path.name + ".download.json")
        value = json.loads(receipt.read_text())
        value["prefix_sha256"] = "0" * 64
        receipt.write_text(json.dumps(value))
    before = list(state["calls"])
    with pytest.raises(ValueError):
        await download_batch(m, out, opts)
    assert state["calls"] == before
