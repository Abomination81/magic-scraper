"""Response bytes remain authoritative across framing, transactions, and replay."""

import hashlib
import sqlite3

import pytest

from magic_scraper.event_spec import EventCaptureOptions
from magic_scraper.event_store import EventStore, EventLimit
from magic_scraper.explore import ExploreRequest
from magic_scraper.explore_durable import stable_request
from magic_scraper.sse_framing import SSEParser, SSELimit


def options(**values):
    return EventCaptureOptions(fetch_streams=values)


def opened(tmp_path, **values):
    store = EventStore(tmp_path, options(**values), {"fixture": 1})
    store.streams.open(
        dict(connection="fixture", url="https://example.com/events", action_id="click", frame_id="real-frame")
    )
    return store


def messages(store):
    return [r for r in store.rows() if r["kind"] == "message"]


@pytest.mark.parametrize(
    "data,expected",
    [
        (b"\xef\xbb\xbfdata: caf\xc3\xa9 \xf0\x9f\x8c\x8e\r\n\r\n", [("café 🌎", "message", "")]),
        (b"data:\n\n", [("", "message", "")]),
        (b"data: a\rdata:b\r\r", [("a\nb", "message", "")]),
        (
            b"id: 1\ndata: a\n\ndata:b\n\nid:\ndata:c\n\n",
            [("a", "message", "1"), ("b", "message", "1"), ("c", "message", "")],
        ),
        (b"event:x\n\ndata:a\n\n", [("a", "message", "")]),
        (b"id:x\nid:y\0z\ndata:\xff\n\n", [("�", "message", "x")]),
        (b"data:unfinished\n", []),
        (b"data:complete\n\ndata:partial", [("complete", "message", "")]),
        (b":comment\r\nretry: 12z\rretry: 0012\r\ndata: ok\r\n\r\n", [("ok", "message", "")]),
    ],
)
def test_framing_at_every_split(data, expected):
    for cut in range(len(data) + 1):
        p = SSEParser()
        found = list(p.feed(data[:cut])) + list(p.feed(data[cut:]))
        assert [(v["data"], v["event"], v["id"]) for v in found] == expected
        assert p.checkpoint()["raw_sha256"] == hashlib.sha256(data).hexdigest()
        p.finish()


def test_no_snapshot_during_partial_chunk_and_no_reuse_after_abandonment():
    p = SSEParser()
    iterator = p.feed(b"data:a\n\ndata:b\n\n")
    assert next(iterator)["data"] == "a"
    with pytest.raises(ValueError):
        p.checkpoint()
    iterator.close()
    with pytest.raises(ValueError):
        p.checkpoint()
    with pytest.raises(ValueError):
        list(p.feed(b"data:c\n\n"))


def test_limited_parser_retains_dispatched_prefix():
    p = SSEParser(max_line_bytes=8)
    iterator = p.feed(b"data:a\n\ndata:too long\n\n")
    assert next(iterator)["data"] == "a"
    with pytest.raises(SSELimit, match="line_byte_budget"):
        list(iterator)


def test_original_bytes_and_faithful_json_replay(tmp_path):
    raw = '\ufeffid: first\r\nevent: row\r\ndata: {"n":9007199254740993,"name":"café 🌎"}\r\n\r\ndata: partial'.encode()
    store = opened(tmp_path)
    for index in range(0, len(raw), 7):
        assert not store.streams.feed("fixture", raw[index : index + 7])
    assert len(messages(store)) == 1
    assert messages(store)[0]["data"] == '{"n":9007199254740993,"name":"café 🌎"}'
    store.streams.end("fixture", "response_ended")
    assert list(store.rows())[-1]["unfinished_event"] is True
    anchor = store.anchor()
    store.close()
    with_store = EventStore(tmp_path, options(), {"fixture": 1})
    try:
        with_store.verify_anchor(anchor)
        assert b"".join(with_store.streams.raw_chunks("fixture")) == raw
        assert len(messages(with_store)) == 1
    finally:
        with_store.close()


def test_failed_database_commit_rolls_back_raw_parser_and_messages(tmp_path):
    store = opened(tmp_path)
    try:
        anchor = store.anchor()
        parser = store.streams.parsers["fixture"].checkpoint()
        store.db.execute(
            "CREATE TRIGGER reject_chunk BEFORE INSERT ON stream_chunks BEGIN SELECT RAISE(ABORT,'fixture'); END"
        )
        store.db.commit()
        with pytest.raises(sqlite3.IntegrityError):
            store.streams.feed("fixture", b'data: {"n":1}\n\n')
        assert store.anchor() == anchor
        assert store.streams.parsers["fixture"].checkpoint() == parser
        assert not messages(store)
        store.db.execute("DROP TRIGGER reject_chunk")
        store.db.commit()
        store.validate()
        store.streams.feed("fixture", b'data: {"n":1}\n\n')
        assert len(messages(store)) == 1
    finally:
        store.close()


def test_committed_suffix_survives_previous_ui_anchor(tmp_path):
    store = opened(tmp_path)
    store.streams.feed("fixture", b'data: {"n":1}\n\n')
    anchor = store.anchor()
    store.streams.feed("fixture", b'data: {"n":2}\n\n: trailer\n')
    store.close()
    store = EventStore(tmp_path, options(), {"fixture": 1})
    try:
        store.verify_anchor(anchor)
        store.recover()
        assert [v["record"]["n"] for v in messages(store)] == [1, 2]
        assert list(store.rows())[-1]["reason"] == "process_interrupted"
        assert "interrupted_capture" in store.state["issues"]
        store.validate()
    finally:
        store.close()


def test_framing_overflow_keeps_original_chunk_and_complete_prefix(tmp_path):
    store = opened(tmp_path, line_bytes=8)
    data = b"data:a\n\ndata:too long\n\n"
    assert store.streams.feed("fixture", data) == "stream_line_byte_budget"
    assert [v["data"] for v in messages(store)] == ["a"]
    store.streams.end("fixture", "framing_limit")
    store.close()
    store = EventStore(tmp_path, options(line_bytes=8), {"fixture": 1})
    try:
        assert b"".join(store.streams.raw_chunks("fixture")) == data
        assert list(store.rows())[-1]["framing_failed"] is True
    finally:
        store.close()


@pytest.mark.parametrize("kind", ["raw", "state", "projection", "anchor", "end"])
def test_tampering_rejected(tmp_path, kind):
    store = opened(tmp_path)
    store.streams.feed("fixture", b'data: {"n":1}\n\n')
    store.streams.end("fixture", "response_ended")
    anchor = store.anchor()
    if kind == "raw":
        store.db.execute("UPDATE stream_chunks SET raw=? WHERE n=1", (b"data:bad\n\n",))
    elif kind == "state":
        store.db.execute(
            "UPDATE stream_chunks SET body=replace(body,'state_sha256','forged_state') WHERE n=1"
        )
    elif kind == "projection":
        store.db.execute("UPDATE journal SET body=replace(body,'9007199254740993','0') WHERE n=2")
        store.db.execute("UPDATE journal SET body=replace(body,'event_name','forged_name') WHERE n=2")
    elif kind == "end":
        store.db.execute("UPDATE journal SET body=replace(body,'response_ended','forged_reason') WHERE n=3")
    else:
        anchor["fetch_streams"]["raw_bytes"] += 1
        with pytest.raises(ValueError, match="checkpoint"):
            store.verify_anchor(anchor)
        store.close()
        return
    store.db.commit()
    store.close()
    with pytest.raises(ValueError):
        EventStore(tmp_path, options(), {"fixture": 1})


def test_runtime_ceiling_replay_and_identity(tmp_path):
    store = opened(tmp_path, max_bytes=100)
    store.streams.feed("fixture", b"data:a\n\n")
    store.streams.end("fixture", "response_ended")
    store.close()
    store = EventStore(tmp_path, options(max_bytes=200), {"fixture": 1})
    store.close()
    with pytest.raises(ValueError, match="bounds"):
        EventStore(tmp_path, options(max_bytes=1), {"fixture": 1})
    base = ExploreRequest(url="https://example.com", event_capture={})
    assert "fetch_streams" not in base.model_dump()["event_capture"]
    one = base.model_copy(update={"event_capture": options(max_bytes=100)})
    two = base.model_copy(update={"event_capture": options(max_bytes=200)})
    assert stable_request(one.model_dump()) == stable_request(two.model_dump())
    three = base.model_copy(update={"event_capture": options(line_bytes=20)})
    assert stable_request(one.model_dump()) != stable_request(three.model_dump())


def test_message_limit_does_not_commit_half_chunk(tmp_path):
    store = EventStore(tmp_path, EventCaptureOptions(fetch_streams={}, max_messages=1), {})
    store.streams.open(dict(connection="fixture", url="https://example.com"))
    before = store.anchor()
    with pytest.raises(EventLimit):
        store.streams.feed("fixture", b"data:a\n\ndata:b\n\n")
    assert store.anchor() == before
    assert not messages(store)
    store.validate()
    store.close()


def test_binary_export_rebuilds_missing_artifact_and_rejects_changed_bytes(tmp_path):
    from pathlib import Path
    from magic_scraper.fetch_stream_export import export

    store = opened(tmp_path)
    data = b"data: a\n\n: exact trailing bytes\r\n\xff"
    store.streams.feed("fixture", data)
    store.streams.end("fixture", "response_ended")
    receipt = next(iter(export(store.streams).values()))
    path = Path(receipt["path"])
    assert path.read_bytes() == data
    path.unlink()
    store.close()
    store = EventStore(tmp_path, options(), {"fixture": 1})
    assert next(iter(export(store.streams).values())) == receipt
    assert path.read_bytes() == data
    path.write_bytes(b"changed")
    store.close()
    with pytest.raises(ValueError, match="export changed"):
        EventStore(tmp_path, options(), {"fixture": 1})


def test_raw_export_prefix_does_not_erase_committed_suffix(tmp_path):
    from pathlib import Path
    from magic_scraper.fetch_stream_export import export

    store = opened(tmp_path)
    store.streams.feed("fixture", b"data: a\n\n")
    first = next(iter(export(store.streams).values()))
    anchor = store.anchor()
    store.streams.feed("fixture", b"data: b\n\n")
    store.close()
    store = EventStore(tmp_path, options(), {"fixture": 1})
    try:
        store.verify_anchor(anchor)
        store.recover()
        second = next(iter(export(store.streams).values()))
        assert Path(first["path"]).read_bytes() == b"data: a\n\n"
        assert Path(second["path"]).read_bytes() == b"data: a\n\ndata: b\n\n"
        assert first["path"] != second["path"]
    finally:
        store.close()
