"""Observed stream boundaries, durable interruption, and offline replay."""

import json
import sqlite3
from contextlib import closing

import pytest
from filelock import FileLock

from test_event_capture import event_site as fixture, policy, rows
from test_operation_sessions import new_profile
from test_native_replay import expire, no_client
from magic_scraper.event_spec import EventCaptureOptions
from magic_scraper.event_store import EventStore, EventLimit
from magic_scraper.explore import explore
from magic_scraper.browser import capture
from magic_scraper.discovery import Discovery

event_site = fixture


async def test_sse_multiline_repeated_ids_and_reconnect(event_site, tmp_path):
    base, _, hits, sent = event_site
    result, _ = await explore(policy(base + "/reconnect", event_capture={"window_seconds": 0.5}), tmp_path)
    saved = rows(tmp_path)
    data = [r for r in saved if r["event_name"] == "record"]
    assert [r["record"]["part"] for r in data] == list("αβγδε")
    assert [r["event_id"] for r in data] == ["repeated", "repeated", "", "resume", "resume"]
    assert data[0]["data"] == '{"part":\n"α"}'
    assert hits["main /repeat"] == 2
    assert sent == [("last_event_id", None), ("last_event_id", "resume")]
    assert len({r["connection"] for r in saved}) == 2
    assert result["events"]["capture_complete"]


async def test_sse_connection_budget_blocks_reconnect_before_server(event_site, tmp_path):
    base, _, hits, _ = event_site
    result, _ = await explore(
        policy(base + "/reconnect", event_capture={"window_seconds": 0.3, "max_connections": 1}), tmp_path
    )
    assert hits["main /repeat"] == 1
    assert result["events"]["messages"] == 4
    assert "event_connection_budget" in result["events"]["issues"]


async def test_sse_admission_stays_installed_through_context_shutdown(event_site, tmp_path, monkeypatch):
    from playwright.async_api import BrowserContext

    base, _, hits, _ = event_site
    original = BrowserContext.close
    outcomes = []

    async def close(context, *args, **kwargs):
        for page in context.pages:
            if page.url == base + "/reconnect":
                outcomes.append(
                    await page.evaluate("""() => new Promise(resolve => {
                      const source = new EventSource('/repeat');
                      source.onopen = () => {source.close();resolve('opened')};
                      source.onerror = () => {source.close();resolve('blocked')};
                    })""")
                )
        return await original(context, *args, **kwargs)

    monkeypatch.setattr(BrowserContext, "close", close)
    await explore(
        policy(base + "/reconnect", event_capture={"window_seconds": 0.1, "max_connections": 1}), tmp_path
    )
    assert outcomes == ["blocked"]
    assert hits["main /repeat"] == 1


async def test_active_sse_bound_is_enforced_before_requests(event_site, tmp_path):
    base, _, hits, _ = event_site
    result, _ = await explore(
        policy(base + "/many-feeds", event_capture={"window_seconds": 0.2, "max_active_connections": 1}),
        tmp_path,
    )
    assert hits["main /hold"] == 1
    assert "event_active_connection_budget" in result["events"]["issues"]


@pytest.mark.parametrize("enabled", [False, True])
async def test_pristine_frame_cannot_create_shared_worker(event_site, tmp_path, enabled):
    base, _, hits, _ = event_site
    _, report = await explore(
        policy(base + "/pristine-worker", event_capture={} if enabled else None), tmp_path
    )
    assert hits["main /pristine-worker"] == 1
    assert hits["outside /ws"] == 0
    assert any(d["reason"] == "worker_network_not_governed" for d in report["ui"]["deferred"])


@pytest.mark.parametrize("path", ["/worker", "/push?mode=ws&outside=1"])
async def test_discovery_browser_applies_socket_policy(event_site, path):
    base, _, hits, _ = event_site
    d = Discovery(policy(base + path, event_capture=None))
    try:
        await capture(d)
        assert hits["main " + path.split("?")[0]] == 1
        assert hits["outside /ws"] == 0
        assert d.capture_incomplete and d.transport.socket_events
    finally:
        await d.transport.close()


async def test_socket_request_ceiling_before_connect(event_site, tmp_path):
    base, _, hits, _ = event_site
    result, _ = await explore(policy(base + "/push?mode=ws", max_requests=1), tmp_path)
    assert hits["main /push"] == 1 and hits["main /ws"] == 0
    assert "request_budget" in result["events"]["issues"]


async def test_expired_event_capture_replays_without_client(event_site, tmp_path, monkeypatch):
    base, _, hits, _ = event_site
    with closing(new_profile(tmp_path, base=base)):
        pass
    req = policy(base + "/push", access_profile="fixture", profiles_dir=str(tmp_path / "profiles"))
    out = tmp_path / "job"
    first, _ = await explore(req, out)
    profile, saved = expire(tmp_path)
    before, data = dict(hits), (out / "event-records.jsonl").read_bytes()
    monkeypatch.setattr("httpx.AsyncClient", no_client)
    replay, _ = await explore(req, out)
    assert replay["events"] == first["events"]
    assert (out / "event-records.jsonl").read_bytes() == data
    assert profile.read_bytes() == saved and dict(hits) == before


@pytest.mark.parametrize("partial", [False, True])
async def test_expired_event_capture_preserves_pending_work(event_site, tmp_path, monkeypatch, partial):
    base, _, hits, _ = event_site
    with closing(new_profile(tmp_path, base=base)):
        pass
    req = policy(
        base + "/two-popups",
        access_profile="fixture",
        profiles_dir=str(tmp_path / "profiles"),
        max_branches_per_run=1,
        max_actions=10,
        max_action_depth=1,
        discover_popups=True,
    )
    out = tmp_path / "job"
    if partial:
        result, _ = await explore(req, out)
        assert result["ui_pending_branches"] > 0
    profile, saved = expire(tmp_path)
    before = dict(hits)
    files = {p: p.read_bytes() for p in out.rglob("*") if p.is_file() and not p.name.endswith(".lock")}
    monkeypatch.setattr("httpx.AsyncClient", no_client)
    with pytest.raises(ValueError, match="Access profile expired"):
        await explore(req, out)
    assert dict(hits) == before and profile.read_bytes() == saved
    assert files == {
        p: p.read_bytes() for p in out.rglob("*") if p.is_file() and not p.name.endswith(".lock")
    }
    if not partial:
        assert not out.exists()


@pytest.mark.parametrize("damage", ["symlink", "forged_receipt", "lock"])
async def test_replay_local_authority_checks_precede_network(event_site, tmp_path, damage):
    base, _, hits, _ = event_site
    req = policy(base + "/push")
    out = tmp_path / "job"
    await explore(req, out)
    before = dict(hits)
    lock = None
    if damage == "lock":
        lock = FileLock(out / "ui.lock", timeout=0)
        lock.acquire()
    elif damage == "symlink":
        artifact = out / "event-records.jsonl"
        artifact.rename(tmp_path / "other.jsonl")
        artifact.symlink_to(tmp_path / "other.jsonl")
    else:
        with sqlite3.connect(out / "events.sqlite3") as db:
            raw = json.loads(db.execute("SELECT value FROM meta WHERE key='export'").fetchone()[0])
            raw["rows"] += 1
            db.execute("UPDATE meta SET value=? WHERE key='export'", (json.dumps(raw),))
    try:
        with pytest.raises(ValueError):
            await explore(req, out)
        assert dict(hits) == before
    finally:
        if lock:
            lock.release()


def test_interrupted_committed_suffix_survives_without_invented_completion(tmp_path):
    options, contract = EventCaptureOptions(), {"id": "interrupted-fixture"}
    with closing(EventStore(tmp_path, options, contract)) as store:
        store.append(dict(kind="open", connection="a", protocol="sse", url="https://example.com/stream"))
        store.append(dict(kind="message", connection="a", payload='{"n":1}'))
        anchor = store.anchor()
        store.append(dict(kind="message", connection="a", payload='{"n":2}'))
    with closing(EventStore(tmp_path, options, contract)) as store:
        store.verify_anchor(anchor)
        store.recover()
        assert [r["record"]["n"] for r in store.rows() if r["kind"] == "message"] == [1, 2]
        assert list(store.rows())[-1]["reason"] == "process_interrupted"
        assert not store.report()["capture_complete"]
        store.validate()
        with pytest.raises(ValueError, match="ended"):
            store.append(dict(kind="message", connection="a", payload="{}"))


@pytest.mark.parametrize("field", ["bytes", "messages", "connections", "payload_bytes"])
def test_checkpoint_counter_tamper_cannot_hide_behind_valid_chain(tmp_path, field):
    with closing(EventStore(tmp_path, EventCaptureOptions(), {})) as store:
        store.append(dict(kind="open", connection="a", protocol="sse", url="https://example.com"))
        anchor = store.anchor()
        anchor[field] += 1
        with pytest.raises(ValueError, match="accounting"):
            store.verify_anchor(anchor)


def test_connection_limit_survives_reopening_store(tmp_path):
    options = EventCaptureOptions(max_connections=1)
    with closing(EventStore(tmp_path, options, {})) as store:
        store.append(dict(kind="open", connection="a", protocol="sse", url="https://example.com"))
        store.append(dict(kind="end", connection="a"))
    with closing(EventStore(tmp_path, options, {})) as store:
        with pytest.raises(EventLimit, match="connection_budget"):
            store.append(dict(kind="open", connection="b", protocol="sse", url="https://example.com"))
        store.validate()


async def test_cross_site_frame_stream_has_actual_target_evidence(event_site, tmp_path):
    from urllib.parse import urlsplit

    base, _, hits, _ = event_site
    req = policy(
        base + "/cross-frame", allowed_hosts=[urlsplit(base.replace("127.0.0.1", "localhost")).netloc]
    )
    result, report = await explore(req, tmp_path)
    assert hits["main /feed"] == 1
    records = rows(tmp_path)
    assert [r["record"]["id"] for r in records if r.get("event_name") == "record"] == [0, 1, 2], report["ui"][
        "deferred"
    ]
    assert all(r["frame_id"] and r["target_association"] == "cdp_frame_id" for r in records)
    assert result["events"]["capture_complete"]


@pytest.mark.parametrize("ceiling", ["max_connections", "max_active_connections"])
async def test_concurrent_socket_robots_checks_cannot_overbook_slots(event_site, ceiling):
    from urllib.parse import urlsplit
    import asyncio
    from magic_scraper.browser_runtime import BrowserRuntime
    from magic_scraper.transport import Transport
    from magic_scraper.worker_policy import new_page

    base, other, hits, _ = event_site
    req = policy(
        base, allowed_hosts=[urlsplit(other).netloc], respect_robots=True, event_capture={ceiling: 1}
    )
    transport = Transport(req)
    try:
        async with BrowserRuntime("chromium") as runtime:
            context = await transport.browser_context(runtime.browser, service_workers="block")
            gate = context._magic_sockets
            gate.options = req.event_capture
            page = await new_page(context)
            await page.evaluate(
                "(url)=>{for(let i=0;i<8;i++)new WebSocket(url)}", other.replace("http:", "ws:") + "/ws"
            )
            await asyncio.sleep(0.3)
            assert hits["outside /robots.txt"] >= 1
            assert hits["outside /ws"] == 1
            assert gate.connections == 1
            assert sum(e["reason"] == "socket_connection_budget" for e in transport.socket_events) == 7
            await context.close()
            await context._magic_workers.close()
    finally:
        await transport.close()
