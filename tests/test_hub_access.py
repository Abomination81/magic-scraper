"""Scoped repository credentials, sealed files, independent CDN delivery and verified renewal."""

import json
from pathlib import Path

import httpx
import pytest

import test_hub as fixtures
from test_hub import COMMIT, MARKER, request
from magic_scraper.downloads import DownloadRequest, download
from magic_scraper.file_batch import FileItem
from magic_scraper.hub import harvest_hub
from magic_scraper.sessions import PrepareSessionRequest, ProfileLease, prepare_session

hub_site = fixtures.hub_site


def records(path):
    return fixtures.records(Path(path))


def prep(base, root, repo="org/demo"):
    return PrepareSessionRequest(
        url=base + "/prepare?repo=" + repo,
        access_profile="hub",
        profiles_dir=str(root / "profiles"),
        ready_selector="#ready",
        browser="chromium",
        allow_private=True,
        respect_robots=False,
        delay=0,
        max_seconds=30,
        probes=[
            dict(
                url=base + "/api/datasets/" + repo + "/revision/main?expand=sha",
                response_kind="object",
                expected_values={"/sha": COMMIT},
            )
        ],
    )


def scoped_request(base, state, root, **kw):
    return request(
        base, state, access_profile="hub", profiles_dir=str(root / "profiles"), respect_robots=False, **kw
    )


def assert_payloads(result, state):
    manifest = records(result["artifacts"]["manifest"]["path"])
    for task in records(result["batch"]["artifacts"]["files"]["path"]):
        assert Path(task["file"]).read_bytes() == state["payloads"][task["item"]["name"]]
    assert all(item.get("native_read", {}).get("seal") for item in manifest)
    assert MARKER not in json.dumps(result)
    assert all(not c["cookie"] and not c["authorization"] for c in state["cdn_calls"])


async def test_two_repositories_scoped_listing_files_and_zero_reuse(hub_site, tmp_path):
    base, state = hub_site
    state["auth"] = True
    prepared = {}
    for repo in ("org/demo", "org/other"):
        prepared[repo] = await prepare_session(prep(base, tmp_path, repo))
    for repo in prepared:
        req = scoped_request(
            base, state, tmp_path, repo_id=repo, access_binding=prepared[repo]["probes"][0]["access_binding"]
        )
        out = tmp_path / repo.split("/")[1]
        before = len(state["calls"]) + len(state["cdn_calls"])
        result = await harvest_hub(req, out)
        assert result["accepted"], result
        assert result["requests_this_run"] == len(state["calls"]) + len(state["cdn_calls"]) - before
        assert_payloads(result, state)
        before = len(state["calls"]) + len(state["cdn_calls"])
        reused = await harvest_hub(req, out)
        assert reused["accepted"] and reused["requests_this_run"] == 0
        assert len(state["calls"]) + len(state["cdn_calls"]) == before
    for path, header, _ in state["headers"]:
        if path.startswith(("/api/", "/datasets/")):
            repo = "org/other" if "/org/other/" in path else "org/demo"
            assert header == "Bearer " + state["tokens"][repo]


async def test_scoped_range_resume_uses_new_signed_url_without_credentials(hub_site, tmp_path):
    base, state = hub_site
    state["auth"] = True
    await prepare_session(prep(base, tmp_path))
    req = scoped_request(base, state, tmp_path, include=["data/one.bin"])
    first = await harvest_hub(req.model_copy(update={"max_total_bytes": 50_000}), tmp_path / "out")
    assert not first["accepted"] and first["batch"]["body_bytes_received_this_run"] > 0
    final = await harvest_hub(req, tmp_path / "out")
    assert final["accepted"], final
    assert state["signed"] == 2 and any(c["range"] for c in state["cdn_calls"])
    assert_payloads(final, state)


@pytest.mark.parametrize("phase", ["tree", "file"])
async def test_native_expiry_repair_keeps_pinned_inventory_and_file_bytes(hub_site, tmp_path, phase):
    base, state = hub_site
    state["auth"] = True
    preparation = prep(base, tmp_path)
    await prepare_session(preparation)
    req = scoped_request(base, state, tmp_path, include=["data/one.bin"], session_repair=preparation)
    out = tmp_path / "out"
    if phase == "file":
        first = await harvest_hub(
            req.model_copy(update={"max_total_bytes": 50_000, "session_repair": None}), out
        )
        assert not first["accepted"] and state["signed"] == 1
    state["expire_phase"] = phase
    before = len(state["calls"]) + len(state["cdn_calls"])
    result = await harvest_hub(req, out)
    assert result["accepted"] and result["commit"] == COMMIT, result
    assert len(result["session_repairs"]) == 1 and result["session_repairs"][0]["status"] == "verified"
    assert result["requests_this_run"] == len(state["calls"]) + len(state["cdn_calls"]) - before
    if phase == "file":
        assert any(c["range"] for c in state["cdn_calls"])
    assert_payloads(result, state)
    history = (out / "hub-session-repair.json").read_bytes()
    again = await harvest_hub(req, out)
    assert again["requests_this_run"] == 0 and again["session_repairs"] == []
    assert (out / "hub-session-repair.json").read_bytes() == history


@pytest.mark.parametrize(
    "field,value",
    [
        ("repo_id", "org/other"),
        ("commit", "b" * 40),
        ("path", "different.bin"),
        ("expected_size", 1),
        ("source_binding", "f" * 64),
        ("seal", "0" * 64),
    ],
)
async def test_forged_file_descriptors_stop_before_network(hub_site, tmp_path, field, value):
    base, state = hub_site
    state["auth"] = True
    await prepare_session(prep(base, tmp_path))
    result = await harvest_hub(scoped_request(base, state, tmp_path, include=["README.md"]), tmp_path / "out")
    manifest = records(result["artifacts"]["manifest"]["path"])
    item = FileItem.model_validate(manifest[0])
    item.native_read = item.native_read.model_copy(update={field: value})
    calls = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: calls.append(req))) as client:
        with pytest.raises(ValueError, match="integrity"):
            await download(
                DownloadRequest(
                    url=item.url,
                    access_profile="hub",
                    profiles_dir=str(tmp_path / "profiles"),
                    native_read=item.native_read,
                    allow_private=True,
                    respect_robots=False,
                ),
                tmp_path / "forged.bin",
                client=client,
            )
    assert calls == []
    p = ProfileLease("hub", tmp_path / "profiles")
    p.close()


@pytest.mark.parametrize("mode", ["normal", "foreign"])
async def test_cache_redirect_must_match_pinned_repo_file_and_hash(hub_site, tmp_path, mode):
    base, state = hub_site
    state.update(auth=True, cache_mode=mode)
    await prepare_session(prep(base, tmp_path))
    result = await harvest_hub(scoped_request(base, state, tmp_path, include=["README.md"]), tmp_path / "out")
    if mode == "normal":
        assert result["accepted"], result
        assert_payloads(result, state)
        assert any("/api/resolve-cache/" in p for p in state["calls"])
    else:
        assert not result["accepted"]
        assert not any("/api/resolve-cache/" in p for p in state["calls"])


async def test_expired_cdn_url_does_not_repair_or_poison_source_profile(hub_site, tmp_path):
    base, state = hub_site
    state.update(auth=True, expire_cdn_once=True)
    preparation = prep(base, tmp_path)
    await prepare_session(preparation)
    req = scoped_request(base, state, tmp_path, include=["data/one.bin"], session_repair=preparation)
    out = tmp_path / "out"
    first = await harvest_hub(req, out)
    assert not first["accepted"] and first["session_repairs"] == []
    final = await harvest_hub(req.model_copy(update={"retry_failed": True}), out)
    assert final["accepted"] and final["session_repairs"] == []
    assert state["signed"] == 2
    assert_payloads(final, state)


async def test_repair_ceiling_and_failed_probe_preserve_committed_inventory(hub_site, tmp_path):
    base, state = hub_site
    state["auth"] = True
    preparation = prep(base, tmp_path)
    await prepare_session(preparation)
    state.update(expire_phase="tree", repeat_expiry=True)
    req = scoped_request(base, state, tmp_path, session_repair=preparation, max_session_repairs=1)
    result = await harvest_hub(req, tmp_path / "out")
    assert not result["accepted"] and len(result["session_repairs"]) == 1
    assert result["initial_inventory"]["pages"] == 1
    profile = tmp_path / "profiles/hub.json"
    original = profile.read_bytes()
    state["head"] = "b" * 40
    second = await harvest_hub(req, tmp_path / "out")
    assert second["session_repairs"][0]["status"] == "failed"
    assert second["initial_inventory"] == result["initial_inventory"]
    # Opening a gate-preserving lease can revise bookkeeping; failed browser promotion must retain credential material.
    before, after = json.loads(original), json.loads(profile.read_bytes())
    assert before["access_bindings"] == after["access_bindings"]
    assert before["native_file_signing_key"] == after["native_file_signing_key"]


async def test_repair_keeps_unrelated_operations_and_origin_cooldowns(hub_site, tmp_path):
    base, state = hub_site
    state["auth"] = True
    await prepare_session(prep(base, tmp_path))
    from magic_scraper.access import AccessController

    p = ProfileLease("hub", tmp_path / "profiles")
    gate = AccessController(p.data["access"])
    gate.observe(base + "/other", "forbidden", operation="unrelated")
    p.data["access"] = gate.states
    p.dirty = True
    p.close()
    result = await harvest_hub(scoped_request(base, state, tmp_path, retry_failed=True), tmp_path / "out")
    assert result["accepted"]
    assert result["access"]["origin_states"][base]["operations"]["unrelated"]["kind"] == "forbidden"


def test_default_file_and_hub_serialization_preserves_old_contracts():
    item = FileItem(url="https://example.org/file")
    assert "native_read" not in item.model_dump()
    assert len(json.loads(item.transfer_contract())) == 4
    assert "native_read" not in DownloadRequest(url=item.url).model_dump()
    from magic_scraper.hub import HubRequest

    values = HubRequest(repo_id="org/demo").model_dump()
    assert not {"access_binding", "session_repair", "max_session_repairs"} & set(values)


@pytest.mark.parametrize("limit", [3, 4, 6])
async def test_hub_repair_shares_request_budget(hub_site, tmp_path, limit):
    base, state = hub_site
    state["auth"] = True
    preparation = prep(base, tmp_path).model_copy(update={"timeout": 1, "max_seconds": 5})
    await prepare_session(preparation)
    state["expire_phase"] = "tree"
    before = len(state["calls"]) + len(state["cdn_calls"])
    result = await harvest_hub(
        scoped_request(base, state, tmp_path, session_repair=preparation, max_requests=limit, max_seconds=10),
        tmp_path / "out",
    )
    assert not result["accepted"]
    assert result["requests_this_run"] <= limit
    assert len(state["calls"]) + len(state["cdn_calls"]) - before <= result["requests_this_run"]
    assert result["initial_inventory"]["pages"] == 1


async def test_expired_profile_can_repair_before_first_hub_checkpoint(hub_site, tmp_path):
    base, state = hub_site
    state["auth"] = True
    preparation = prep(base, tmp_path)
    await prepare_session(preparation)
    p = ProfileLease("hub", tmp_path / "profiles")
    p.data["expires_at"] = 1
    p.dirty = True
    p.close()
    result = await harvest_hub(
        scoped_request(base, state, tmp_path, session_repair=preparation), tmp_path / "out"
    )
    assert result["accepted"] and len(result["session_repairs"]) == 1
    assert_payloads(result, state)


async def test_wrong_repository_binding_stops_without_request_and_releases_lease(hub_site, tmp_path):
    base, state = hub_site
    state["auth"] = True
    prepared = await prepare_session(prep(base, tmp_path, "org/other"))
    req = scoped_request(base, state, tmp_path, access_binding=prepared["probes"][0]["access_binding"])
    before = len(state["calls"])
    for _ in range(2):
        with pytest.raises(ValueError, match="differs"):
            await harvest_hub(req, tmp_path / "out")
    assert len(state["calls"]) == before
    p = ProfileLease("hub", tmp_path / "profiles")
    p.close()


async def test_origin_cooldown_prevents_source_and_repair_requests(hub_site, tmp_path):
    import time
    from magic_scraper.access import AccessController

    base, state = hub_site
    state["auth"] = True
    preparation = prep(base, tmp_path)
    await prepare_session(preparation)
    p = ProfileLease("hub", tmp_path / "profiles")
    gate = AccessController(p.data["access"])
    gate.observe(base, "rate_limited", {"retry-after": "3600"})
    p.data["access"] = gate.states
    p.dirty = True
    p.close()
    before = len(state["calls"])
    result = await harvest_hub(
        scoped_request(base, state, tmp_path, session_repair=preparation, retry_failed=True), tmp_path / "out"
    )
    assert not result["accepted"] and result["reason"] == "fetch:rate_limited"
    assert result["session_repairs"] == [] and result["requests_this_run"] == 0
    assert len(state["calls"]) == before
    assert result["access"]["origin_states"][base]["retry_at"] > time.time()
