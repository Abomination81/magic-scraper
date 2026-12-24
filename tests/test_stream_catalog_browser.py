"""Browser and checkpoint behavior of stream-aware API discovery."""

import hashlib
from urllib.parse import urlsplit

import pytest

from magic_scraper.explore import explore
from magic_scraper.models import ApiOperation
from magic_scraper.recipes import compile_operation
from test_event_capture import event_site as event_fixture, policy
from test_fetch_stream_capture import fetch_site as fetch_fixture

event_site = event_fixture
fetch_site = fetch_fixture


def stream_ops(report):
    return [op for op in report["api_catalog"] if op.get("stream")]


@pytest.mark.parametrize(
    "format,method,consumer,path",
    [
        ("ndjson", "GET", "fetch", "/page"),
        ("jsonlines", "POST", "fetch", "/popup"),
        ("sse", "POST", "xhr", "/frame"),
        ("jsonlines", "GET", "xhr", "/cross-frame"),
    ],
)
async def test_observed_stream_contract_and_zero_request_resume(
    fetch_site, tmp_path, monkeypatch, format, method, consumer, path
):
    from playwright.async_api import BrowserType

    if path == "/cross-frame":
        launch = BrowserType.launch

        async def isolated(browser_type, **kw):
            kw["args"] = list(kw.get("args", [])) + ["--site-per-process"]
            return await launch(browser_type, **kw)

        monkeypatch.setattr(BrowserType, "launch", isolated)
    base, state, hits, acks, payload = fetch_site
    state.update(method=method, consumer=consumer, compression="gzip")
    if format != "sse":
        state.update(
            line_format=format,
            mime="application/jsonl" if format == "jsonlines" else "application/x-ndjson",
            final_newline=format != "jsonlines",
        )
    req = policy(
        base + path,
        event_capture={"window_seconds": 0.4, "fetch_streams": {"json_lines": {}}},
        allowed_read_posts=[base + "/events"],
        discover_popups=True,
        max_actions=int(path == "/popup"),
        max_action_depth=int(path == "/popup"),
        max_states=4,
        allowed_hosts=[urlsplit(base).netloc, urlsplit(base.replace("127.0.0.1", "localhost")).netloc],
    )
    result, report = await explore(req, tmp_path)
    (op,) = stream_ops(report)
    assert op["url"].endswith("/events") and op["method"] == method and op["status_code"] == 200
    assert op["state"] == "observed" and op["response_kind"] == "stream"
    assert op["record_count_observed"] == 4 and op["response_fields"] == ["/id", "/text", "/url"]
    assert op["stream"]["protocol"] == "fetch_" + format
    assert op["stream"]["response_sha256"] == hashlib.sha256(payload()).hexdigest()
    assert op["stream"]["target_id"] and op["stream"]["frame_id"] and op["stream"]["network_request_id"]
    if method == "POST":
        assert op["stream"]["request_identity"] == "url_and_body_hashes"
    with pytest.raises(ValueError, match="not a pagination recipe"):
        compile_operation(ApiOperation.model_validate(op), allow_read_post=True)
    assert hits[method + " /events"] == 1 and len(acks) == 1 and result["events"]["capture_complete"]
    before = dict(hits)
    saved = (tmp_path / "event-records.jsonl").read_bytes()

    async def forbidden(*args):
        raise AssertionError("Local catalog reuse cannot launch a browser")

    monkeypatch.setattr("magic_scraper.browser_runtime.BrowserRuntime.__aenter__", forbidden)
    again, replayed = await explore(req, tmp_path)
    assert stream_ops(replayed) == [op] and again["metrics"]["requests"] == 0 and dict(hits) == before
    assert (tmp_path / "event-records.jsonl").read_bytes() == saved


async def test_native_sse_and_websocket_catalog_keep_binary_and_control_messages(event_site, tmp_path):
    base, _, hits, _ = event_site
    req = policy(base + "/push")
    _, report = await explore(req, tmp_path)
    ops = {op["stream"]["protocol"]: op for op in stream_ops(report)}
    assert set(ops) == {"sse", "websocket"}
    # Three row messages plus the valid JSON {} terminal/control message.
    assert ops["sse"]["record_count_observed"] == 4 and ops["sse"]["stream"]["non_json_messages"] == 0
    assert (
        ops["websocket"]["record_count_observed"] == 2 and ops["websocket"]["stream"]["binary_messages"] == 1
    )
    assert "/precise" in ops["websocket"]["response_fields"]
    assert all(op["stream"]["source_complete"] is None for op in ops.values())
    before = dict(hits)
    _, replay = await explore(req, tmp_path)
    assert stream_ops(replay) == stream_ops(report) and dict(hits) == before


@pytest.mark.parametrize("damage", ["count", "field", "source"])
async def test_resealed_catalog_corruption_fails_before_browser(fetch_site, tmp_path, monkeypatch, damage):
    base, state, hits, _, _ = fetch_site
    state.update(line_format="ndjson", mime="application/x-ndjson")
    req = policy(base + "/page", event_capture={"window_seconds": 0.3, "fetch_streams": {"json_lines": {}}})
    await explore(req, tmp_path)

    import json
    import sqlite3
    from magic_scraper.batch_spec import digest
    from magic_scraper.recipes import canonical
    from magic_scraper.ui_checkpoint import manifest

    with sqlite3.connect(tmp_path / "ui.sqlite3") as db:
        key, row = next(
            (key, json.loads(raw))
            for key, raw in db.execute("SELECT key,body FROM entries WHERE kind='api'")
            if json.loads(raw).get("stream")
        )
        if damage == "count":
            row["record_count_observed"] += 1
        elif damage == "field":
            row["response_fields"].append("/invented")
        else:
            row["stream"]["response_sha256"] = "a" * 64
        raw = canonical(row)
        db.execute(
            "UPDATE entries SET body=?,hash=?,bytes=? WHERE kind='api' AND key=?",
            (raw, digest(raw), len(raw.encode()), key),
        )
        marks = {
            (kind, key): (hashed, size)
            for kind, key, hashed, size in db.execute("SELECT kind,key,hash,bytes FROM entries")
        }
        db.execute("UPDATE meta SET value=? WHERE key='manifest'", (canonical(manifest(marks)),))
        db.execute(
            "UPDATE meta SET value=? WHERE key='bytes'", (canonical(sum(v[1] for v in marks.values())),)
        )
    before = dict(hits)

    async def forbidden(*args):
        raise AssertionError("Corrupt catalog must fail before browser startup")

    monkeypatch.setattr("magic_scraper.browser_runtime.BrowserRuntime.__aenter__", forbidden)
    with pytest.raises(ValueError, match="Stream catalog differs"):
        await explore(req, tmp_path)
    assert dict(hits) == before
