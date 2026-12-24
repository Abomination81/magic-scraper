"""Real original browser streams produce records and hidden resource links."""

import hashlib
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from magic_scraper.explore import explore
from test_event_capture import policy, rows
from test_fetch_stream_capture import fetch_site as fixture, raw_and_entries

fetch_site = fixture


@pytest.mark.parametrize(
    "method,consumer,compression",
    [
        ("GET", "fetch", "identity"),
        ("POST", "fetch", "gzip"),
        ("GET", "xhr", "gzip"),
        ("POST", "xhr", "identity"),
    ],
)
async def test_original_ndjson_body_page_links_and_local_replay(
    fetch_site, tmp_path, method, consumer, compression
):
    base, state, hits, acks, payload = fetch_site
    state.update(
        line_format="ndjson",
        mime="application/x-ndjson",
        method=method,
        consumer=consumer,
        compression=compression,
    )
    req = policy(
        base + "/page",
        event_capture={"window_seconds": 0.3, "fetch_streams": {"json_lines": {}}},
        allowed_read_posts=[base + "/events"],
    )
    result, report = await explore(req, tmp_path)
    saved = rows(tmp_path)
    assert [r["record"]["id"] for r in saved] == list(range(4))
    assert all(
        r["protocol"] == "fetch_ndjson" and r["json_line"]["line"] == i + 1 for i, r in enumerate(saved)
    )
    assert hits[method + " /events"] == 1
    assert hits[("POST" if method == "GET" else "GET") + " /events"] == 0
    assert acks and acks[-1]["count"] == ["4"] and acks[-1]["last"] == ["café 🌎 3"]
    raw, entries = raw_and_entries(tmp_path)
    assert raw == payload()
    end = next(r for r in entries if r["kind"] == "end")
    assert end["source_complete"] and end["response_sha256"] == hashlib.sha256(raw).hexdigest()
    assert result["events"]["capture_complete"]
    assert all(
        any(node["url"] == base + f"/file-{i}.csv" for node in report["graph"]["nodes"]) for i in range(4)
    )
    before = dict(hits)
    replay, _ = await explore(req, tmp_path)
    assert dict(hits) == before and replay["events"]["messages"] == 4
    assert any(path.read_bytes() == raw for path in (tmp_path / "event-streams").glob("*.bin"))


@pytest.mark.parametrize(
    "format,mime,expected,complete",
    [
        ("jsonlines", "application/jsonl", 4, True),
        ("ndjson", "application/x-ndjson", 3, False),
    ],
)
async def test_observed_eof_has_codec_specific_final_line(
    fetch_site, tmp_path, format, mime, expected, complete
):
    base, state, _, acks, payload = fetch_site
    state.update(line_format=format, mime=mime, final_newline=False, delay=0.001)
    result, _ = await explore(
        policy(base + "/page", event_capture={"window_seconds": 0.5, "fetch_streams": {"json_lines": {}}}),
        tmp_path,
    )
    assert len(rows(tmp_path)) == expected
    assert acks and acks[-1]["count"] == ["4"]
    assert raw_and_entries(tmp_path)[0] == payload()
    assert result["events"]["capture_complete"] is complete
    if not complete:
        assert "ndjson_final_delimiter_missing" in result["events"]["issues"]


@pytest.mark.parametrize("path", ["/frame", "/cross-frame", "/popup"])
async def test_line_stream_target_identity(fetch_site, tmp_path, path, monkeypatch):
    from playwright.async_api import BrowserType

    launch = BrowserType.launch

    async def isolated(browser_type, **kw):
        kw["args"] = list(kw.get("args", [])) + ["--site-per-process"]
        return await launch(browser_type, **kw)

    if path == "/cross-frame":
        monkeypatch.setattr(BrowserType, "launch", isolated)
    base, state, _, acks, payload = fetch_site
    state.update(line_format="ndjson", mime="application/x-ndjson")
    req = policy(
        base + path,
        event_capture={"window_seconds": 0.3, "fetch_streams": {"json_lines": {}}},
        allowed_hosts=[urlsplit(base).netloc, urlsplit(base.replace("127.0.0.1", "localhost")).netloc],
        discover_popups=True,
        max_actions=1 if path == "/popup" else 0,
        max_action_depth=1 if path == "/popup" else 0,
        max_states=4,
    )
    result, report = await explore(req, tmp_path)
    saved = rows(tmp_path)
    assert [r["record"]["id"] for r in saved] == list(range(4)), report["ui"]["deferred"]
    assert all(r["target_id"] and r["frame_id"] and r["network_request_id"] for r in saved)
    if path == "/popup":
        assert all(r["action_id"] for r in saved)
    elif path == "/cross-frame":
        assert all(r["target_id"] == r["frame_id"] for r in saved)
    assert result["events"]["capture_complete"] and len(acks) == 1
    assert raw_and_entries(tmp_path)[0] == payload()


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_line_stream_redirect_is_not_reissued(fetch_site, tmp_path, method):
    base, state, hits, acks, payload = fetch_site
    state.update(line_format="ndjson", mime="application/x-ndjson", method=method, redirect=True)
    result, _ = await explore(
        policy(
            base + "/page",
            event_capture={"window_seconds": 0.3, "fetch_streams": {"json_lines": {}}},
            allowed_read_posts=[base + "/redirect", base + "/events"],
        ),
        tmp_path,
    )
    assert len(rows(tmp_path)) == 4 and result["events"]["capture_complete"]
    assert hits[method + " /redirect"] == hits[method + " /events"] == len(acks) == 1
    assert raw_and_entries(tmp_path)[0] == payload()


async def test_line_stream_does_not_authorize_post(fetch_site, tmp_path):
    base, state, hits, acks, _ = fetch_site
    state.update(line_format="ndjson", mime="application/x-ndjson", method="POST")
    result, report = await explore(
        policy(base + "/page", event_capture={"fetch_streams": {"json_lines": {}}}), tmp_path
    )
    assert not hits["POST /events"] and not acks and result["events"]["messages"] == 0
    assert any(r["reason"] == "non_read_request_not_enabled" for r in report["ui"]["deferred"])


async def test_expired_line_capture_replay_and_raw_tamper_precede_network(fetch_site, tmp_path, monkeypatch):
    from contextlib import closing
    from test_operation_sessions import new_profile
    from test_native_replay import expire, no_client

    base, state, hits, _, payload = fetch_site
    state.update(line_format="jsonlines", mime="application/jsonl", final_newline=False)
    with closing(new_profile(tmp_path, base=base)):
        pass
    req = policy(
        base + "/page",
        event_capture={"window_seconds": 0.3, "fetch_streams": {"json_lines": {}}},
        access_profile="fixture",
        profiles_dir=str(tmp_path / "profiles"),
    )
    out = tmp_path / "job"
    first, _ = await explore(req, out)
    raw = next(v for k, v in first["artifacts"].items() if k.startswith("event_stream_"))
    profile, saved_profile = expire(tmp_path)
    before = dict(hits)
    monkeypatch.setattr("httpx.AsyncClient", no_client)
    replay, _ = await explore(req, out)
    assert replay["events"] == first["events"] and replay["events"]["messages"] == 4
    assert dict(hits) == before and profile.read_bytes() == saved_profile
    assert Path(raw["path"]).read_bytes() == payload()
    Path(raw["path"]).write_bytes(b"changed")
    with pytest.raises(ValueError, match="export changed"):
        await explore(req, out)
    assert dict(hits) == before and profile.read_bytes() == saved_profile


@pytest.mark.parametrize("enabled", [False, True])
async def test_line_mime_selection_is_explicit(fetch_site, tmp_path, enabled):
    base, state, _, acks, _ = fetch_site
    state.update(line_format="jsonlines", mime="application/json", final_newline=False)
    json_lines = {"mime_types": {"application/json": "jsonlines"}} if enabled else {}
    result, _ = await explore(
        policy(
            base + "/page", event_capture={"window_seconds": 0.3, "fetch_streams": {"json_lines": json_lines}}
        ),
        tmp_path,
    )
    assert acks and acks[-1]["count"] == ["4"]
    assert result["events"]["messages"] == (4 if enabled else 0)


async def test_window_end_does_not_emit_valid_unterminated_browser_tail(fetch_site, tmp_path):
    base, state, _, acks, payload = fetch_site
    state.update(line_format="jsonlines", mime="application/jsonl", final_newline=False, hold_open=True)
    await explore(
        policy(base + "/page", event_capture={"window_seconds": 0.2, "fetch_streams": {"json_lines": {}}}),
        tmp_path,
    )
    raw, entries = raw_and_entries(tmp_path)
    assert raw == payload() and len(rows(tmp_path)) == 3
    end = next(r for r in entries if r["kind"] == "end")
    assert end["reason"] == "window_ended" and not end["source_complete"]
    assert end["unframed_bytes"] > 0 and not end["terminal_messages"] and not acks


async def test_line_framing_failure_is_visible_with_original_bytes(fetch_site, tmp_path):
    base, state, _, _, payload = fetch_site
    state.update(line_format="ndjson", mime="application/x-ndjson")
    result, _ = await explore(
        policy(
            base + "/page",
            event_capture={"window_seconds": 0.2, "fetch_streams": {"json_lines": {"line_bytes": 8}}},
        ),
        tmp_path,
    )
    assert not result["events"]["capture_complete"]
    assert "json_line_byte_budget" in result["events"]["issues"]
    raw, entries = raw_and_entries(tmp_path)
    assert raw and payload().startswith(raw)
    assert not rows(tmp_path) and any(r["kind"] == "end" and r["framing_failed"] for r in entries)
