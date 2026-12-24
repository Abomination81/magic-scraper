"""Line records retain raw authority through splits, EOF, rollback and replay."""

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from magic_scraper.event_spec import EventCaptureOptions
from magic_scraper.event_store import EventStore, EventLimit
from magic_scraper.explore import ExploreRequest
from magic_scraper.explore_durable import stable_request
from magic_scraper.fetch_stream_export import export
from magic_scraper.jsonl_reader import lines
from magic_scraper.line_stream_framing import LineParser
from magic_scraper.line_stream_spec import LineStreamOptions, line_request
from magic_scraper.recipes import canonical
from magic_scraper.batch_spec import digest


def options(**values):
    return EventCaptureOptions(fetch_streams={"json_lines": values})


def open_line(store, key="line", format="jsonlines"):
    spec = store.options.fetch_streams.json_lines
    mime = next(k for k, v in spec.mime_types.items() if v == format)
    return store.streams.open(
        dict(
            connection=key,
            url="https://example.com/stream",
            response_headers={"content-type": mime},
            line_framing=spec.framing(format),
        )
    )


def messages(store):
    return [r for r in store.rows() if r["kind"] == "message"]


@pytest.mark.parametrize(
    "format,raw",
    [
        ("jsonlines", 'null\nfalse\n0\r\n{"n":9007199254740993,"z":-0,"e":1e309,"text":"café 🌎"}'.encode()),
        ("ndjson", 'null\nfalse\n0\r\n{"$number":"literal","text":"café 🌎"}\r\n'.encode()),
    ],
)
def test_all_splits_and_parser_copies_match_file_reader(tmp_path, format, raw):
    framing = LineStreamOptions().framing(format)
    path = tmp_path / "source.jsonl"
    path.write_bytes(raw)
    expected = [
        {"payload": r["raw_line"], "json_line": r["_source"]}
        for r in lines(path, "stream", line_request(framing), lambda: None)
    ]
    reference = LineParser(framing)
    assert list(reference.feed(raw)) + reference.finish("response_ended") == expected
    final = reference.checkpoint()
    for cut in range(len(raw) + 1):
        parser = LineParser(framing)
        prefix = list(parser.feed(raw[:cut]))
        checkpoint = parser.checkpoint()
        child = parser.copy()
        suffix = list(child.feed(raw[cut:])) + child.finish("response_ended")
        assert prefix + suffix == expected and child.checkpoint() == final
        assert parser.checkpoint() == checkpoint
    parser = LineParser(framing)
    rows = [row for byte in raw for row in parser.feed(bytes([byte]))]
    assert rows + parser.finish("response_ended") == expected


def test_values_and_terminal_record_survive_reopen(tmp_path):
    store = EventStore(tmp_path, options(), {})
    open_line(store)
    raw = b'null\nfalse\n0\n{"n":9007199254740993}'
    store.streams.feed("line", raw)
    assert [r["record"] for r in messages(store)] == [None, False, 0]
    before = store.anchor()
    first = next(iter(export(store.streams).values()))
    store.streams.end("line", "response_ended")
    assert messages(store)[-1]["record"] == {"n": {"$number": "9007199254740993"}}
    assert messages(store)[-1]["stream_terminal"] is True
    store.streams.end("line", "response_ended")
    assert len(messages(store)) == 4
    second = next(iter(export(store.streams).values()))
    assert first == second and Path(first["path"]).read_bytes() == raw
    store.close()
    store = EventStore(tmp_path, options(), {})
    try:
        store.verify_anchor(before)
        assert len(messages(store)) == 4
        end = list(store.rows())[-1]
        assert end["source_complete"] and end["terminal_messages"] == 1
        assert end["response_sha256"] == hashlib.sha256(raw).hexdigest()
        assert end["unframed_bytes"] == 0
    finally:
        store.close()


@pytest.mark.parametrize(
    "reason",
    ["window_ended", "response_failed", "target_detached", "response_length_mismatch", "process_interrupted"],
)
def test_non_eof_end_never_promotes_valid_tail(tmp_path, reason):
    store = EventStore(tmp_path, options(), {})
    open_line(store)
    store.streams.feed("line", b'{"valid":true}')
    if reason == "process_interrupted":
        store.close()
        store = EventStore(tmp_path, options(), {})
        store.recover()
    else:
        store.streams.end("line", reason)
    assert not messages(store)
    end = list(store.rows())[-1]
    assert not end["source_complete"] and end["unframed_bytes"] == 14
    store.validate()
    store.close()


@pytest.mark.parametrize(
    "raw,format,values,error",
    [
        (b'0\n{"x":1,"x":2}\n', "jsonlines", {}, "duplicate_json_key"),
        (b'0\n"\xff"\n', "jsonlines", {}, "invalid_utf8_line"),
        (b"\xef\xbb\xbf0\n", "jsonlines", {}, "jsonl_bom_rejected"),
        (b"0\n\n", "jsonlines", {}, "blank_json_line"),
        (b"0\nNaN\n", "jsonlines", {}, "nonfinite_json_literal"),
        (b'0\n{\r"x":1}\n', "ndjson", {}, "ndjson_embedded_delimiter"),
        (b"0\n{}", "ndjson", {}, "ndjson_final_delimiter_missing"),
        (b'0\n"long"\n', "jsonlines", {"line_bytes": 3}, "json_line_byte_budget"),
        (b"0\n[[[]]]\n", "jsonlines", {"depth": 2}, "json_depth_budget"),
        (b'0\n"long"\n', "jsonlines", {"token_bytes": 3}, "json_token_byte_budget"),
    ],
)
def test_framing_errors_preserve_raw_and_completed_prefix(tmp_path, raw, format, values, error):
    store = EventStore(tmp_path, options(**values), {})
    open_line(store, format=format)
    failure = store.streams.feed("line", raw)
    ending = store.streams.end("line", "response_ended")
    assert error in {failure, ending}
    assert b"".join(store.streams.raw_chunks("line")) == raw
    assert [r["record"] for r in messages(store)] == ([] if raw.startswith(b"\xef") else [0])
    store.close()
    store = EventStore(tmp_path, options(**values), {})
    assert error in store.state["issues"]
    assert list(store.rows())[-1]["framing_failed"]
    store.close()


def test_leniencies_preserve_positions_without_invented_null(tmp_path):
    store = EventStore(tmp_path, options(bom="allow", blank_lines="preserve"), {})
    open_line(store)
    raw = b"\xef\xbb\xbf0\r\n\r\nnull\n"
    store.streams.feed("line", raw)
    store.streams.end("line", "response_ended")
    saved = messages(store)
    assert saved[0]["record"] == 0 and saved[0]["json_line"]["byte_end"] == 6
    assert "record" not in saved[1] and saved[1]["parse_status"] == "blank_line_preserved"
    assert saved[1]["json_line"]["line"] == 2 and saved[1]["json_line"]["byte_start"] == 6
    assert "record" in saved[2] and saved[2]["record"] is None
    store.close()
    store = EventStore(tmp_path, options(bom="allow", blank_lines="preserve"), {})
    assert len(messages(store)) == 3
    store.close()


def test_failed_terminal_commit_rolls_back_final_record(tmp_path):
    store = EventStore(tmp_path, options(), {})
    open_line(store)
    store.streams.feed("line", b'{"last":1}')
    before, parser = store.anchor(), store.streams.parsers["line"].checkpoint()
    store.db.execute(
        "CREATE TRIGGER reject_end BEFORE INSERT ON journal WHEN json_extract(NEW.body,'$.kind')='end' BEGIN SELECT RAISE(ABORT,'fixture'); END"
    )
    store.db.commit()
    with pytest.raises(sqlite3.IntegrityError):
        store.streams.end("line", "response_ended")
    assert store.anchor() == before and store.streams.parsers["line"].checkpoint() == parser
    assert not messages(store) and not store.connection_state["line"]["ended"]
    store.db.execute("DROP TRIGGER reject_end")
    store.db.commit()
    store.streams.end("line", "response_ended")
    assert len(messages(store)) == 1
    store.validate()
    store.close()


def test_terminal_message_budget_preserves_unfinished_tail(tmp_path):
    opts = options().model_copy(update={"max_messages": 1})
    store = EventStore(tmp_path, opts, {})
    open_line(store)
    store.streams.feed("line", b"0\n1")
    before = store.anchor()
    with pytest.raises(EventLimit):
        store.streams.end("line", "response_ended")
    assert store.anchor() == before
    store.streams.end("line", "window_ended")
    assert [r["record"] for r in messages(store)] == [0]
    store.validate()
    store.close()


def test_interleaved_terminal_records_and_sse_chunks(tmp_path):
    store = EventStore(tmp_path, options(), {})
    open_line(store)
    store.streams.open(dict(connection="sse", url="https://example.com/sse"))
    open_line(store, "other", "ndjson")
    store.streams.feed("line", b"0\nfalse")
    store.streams.feed("sse", b'data: {"part":1}\n\n')
    store.streams.end("line", "response_ended")
    store.streams.feed("other", b"null\r\n")
    store.streams.feed("sse", b'data: {"part":2}\n\n')
    store.streams.end("sse", "response_ended")
    store.streams.end("other", "response_ended")
    assert [r["record"] for r in messages(store)] == [0, {"part": 1}, False, None, {"part": 2}]
    store.close()
    store = EventStore(tmp_path, options(), {})
    assert len(messages(store)) == 5
    store.close()


def test_line_contract_is_optional_and_stable(tmp_path):
    old = EventCaptureOptions(fetch_streams={}).model_dump()
    assert "json_lines" not in old["fetch_streams"]
    one = ExploreRequest(url="https://example.com", event_capture=options())
    changed = ExploreRequest(url="https://example.com", event_capture=options(depth=32))
    assert stable_request(one.model_dump()) != stable_request(changed.model_dump())
    store = EventStore(tmp_path, options(), {})
    open_line(store)
    store.streams.feed("line", b"0\n")
    store.close()
    with pytest.raises(ValueError):
        EventStore(tmp_path, options(depth=32), {})
    with pytest.raises(ValueError, match="framing contract"):
        EventStore(tmp_path, EventCaptureOptions(), {})


def test_rehashed_terminal_projection_still_requires_original_raw_bytes(tmp_path):
    store = EventStore(tmp_path, options(), {})
    open_line(store)
    store.streams.feed("line", b"0")
    store.streams.end("line", "response_ended")
    chain, size = "", 0
    for n, text in list(store.db.execute("SELECT n,body FROM journal ORDER BY n")):
        row = json.loads(text)
        if row["kind"] == "message":
            row.update(
                data="1",
                record=1,
                payload_sha256=hashlib.sha256(b"1").hexdigest(),
                numbers=[dict(pointer="", lexeme="1", encoding="integer")],
            )
        body = canonical(row)
        length, hashed = len(body.encode()), digest(body)
        chain = digest(canonical([chain, n, hashed, length]))
        size += length
        store.db.execute(
            "UPDATE journal SET body=?,hash=?,bytes=?,chain=? WHERE n=?", (body, hashed, length, chain, n)
        )
    store.state.update(chain=chain, bytes=size)
    store.set("state", store.state)
    store.db.commit()
    store.close()
    with pytest.raises(ValueError, match="original response bytes"):
        EventStore(tmp_path, options(), {})


def test_chunk_write_failure_does_not_advance_line_parser(tmp_path):
    store = EventStore(tmp_path, options(), {})
    open_line(store)
    before = store.anchor()
    parser = store.streams.parsers["line"].checkpoint()
    store.db.execute(
        "CREATE TRIGGER reject_line_chunk BEFORE INSERT ON stream_chunks BEGIN SELECT RAISE(ABORT,'fixture'); END"
    )
    store.db.commit()
    with pytest.raises(sqlite3.IntegrityError):
        store.streams.feed("line", b"0\n1\n")
    assert store.anchor() == before and store.streams.parsers["line"].checkpoint() == parser
    assert not messages(store)
    store.db.execute("DROP TRIGGER reject_line_chunk")
    store.db.commit()
    store.streams.feed("line", b"0\n1\n")
    store.streams.end("line", "response_ended")
    assert [r["record"] for r in messages(store)] == [0, 1]
    store.validate()
    store.close()


def test_busy_and_abandoned_chunk_reject_checkpoint():
    parser = LineParser(LineStreamOptions().framing("ndjson"))
    chunk = parser.feed(b"0\n1\n")
    assert next(chunk)["payload"] == "0\n"
    with pytest.raises(ValueError):
        parser.checkpoint()
    chunk.close()
    with pytest.raises(ValueError):
        parser.checkpoint()
    with pytest.raises(ValueError):
        list(parser.feed(b"2\n"))
