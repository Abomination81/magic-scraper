"""Offline regression cases for source row and JSON fragment cursors."""

import hashlib
import json

import pytest

from magic_scraper import keychain_results as store


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "ROOT", tmp_path / "runs")


def save_raw(data, **overrides):
    """Use a matching receipt so malformed input reaches the row decoder."""
    root = store.start_run()
    path = root / "records.jsonl"
    path.write_bytes(data)
    receipt = dict(
        path=str(path), bytes=len(data), sha256=hashlib.sha256(data).hexdigest(), rows=len(data.splitlines())
    )
    receipt.update(overrides)
    store.save_index(root, {}, {"records": receipt})
    return root.name


def test_read_saved_survives_stat_fstat_ctime_split(tmp_path):
    # Windows gives os.stat(path).st_ctime_ns (creation) and a later
    # os.fstat(fd).st_ctime_ns (last write) different ticks after the
    # tmp + os.replace write, so comparing across calls false-positives.
    root = store.start_run()
    path = root / "records.jsonl"
    data = b'{"id": 1}\n{"id": 2}\n'
    path.write_bytes(data)
    receipt = dict(
        path=str(path), bytes=len(data), sha256=hashlib.sha256(data).hexdigest(), rows=2
    )
    store.save_index(root, {}, {"records": receipt})
    import magic_scraper.keychain_results as kr

    real_stat = kr.os.stat

    def split_stat(target, *args, **kwargs):
        result = real_stat(target, *args, **kwargs)
        if isinstance(target, (str, kr.os.PathLike)) and str(target).endswith("records.jsonl"):
            values = list(result)
            values[9] = result.st_ctime_ns + 1_000_000_000
            return kr.os.stat_result(values)
        return result

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(kr.os, "stat", split_stat)
        result = store.read_saved(root.name, "records", limit=2)
    assert [row["id"] for row in result["rows"]] == [1, 2]


def test_batch_progress_does_not_restart_section_pagination():
    root = store.start_run()
    sections = store.write_sections(root, {"records": [1], "sources": [2]})
    index = store.save_index(root, {"next_offset": 1}, sections)
    assert store.brief(index)["next_offset"] == 1
    first = store.read_saved(root.name, limit=1)
    assert first["sections"] == {"records": 1}
    last = store.read_saved(root.name, offset=first["next_offset"], limit=1)
    assert last["sections"] == {"sources": 1}
    assert "next_offset" not in last
    assert "next_offset" not in store.read_saved(root.name)


def test_filter_only_matches_projected_json_and_fragments_reassemble_by_character():
    field = "/a~1b/~0/0"
    value = "Straße " + '🧑‍💻e\u0301漢"\\\n' * 2_000
    rows = [
        {"id": 0, "a/b": {"~": ["Straße"]}},
        {"id": 1, "other": "STRASSE"},
        {"id": 2, "a/b": {"~": [value]}, "password": "private"},
        {"id": 3, "a/b": {"~": ["miss"]}},
        {"id": 4, "a/b": {"~": ["strasse"]}},
    ]
    root = store.start_run()
    store.save_index(root, {}, store.write_sections(root, {"records": rows}))
    query = dict(fields=["id", field, "password", "/missing"], contains="STRASSE")
    first = store.read_saved(root.name, "records", **query)
    assert first["rows"] == [{"id": 0, field: "Straße"}]
    assert first["next_offset"] == 2 and "next_char_offset" not in first

    expected = {"id": 2, field: value, "password": "[REDACTED]"}
    text = store.encode(expected)
    pieces = []
    start = 0
    while start < len(text):
        page = store.read_saved(root.name, "records", offset=2, char_offset=start, **query)
        assert page["rows"] == [] and page["row_offset"] == 2
        piece = page["json_fragment"]
        assert piece and text.startswith(piece, start)
        pieces.append(piece)
        start += len(piece)
        if start < len(text):
            assert (page["next_offset"], page["next_char_offset"]) == (2, start)
    assert json.loads("".join(pieces)) == expected
    assert page["next_offset"] == 3 and "next_char_offset" not in page
    tail = store.read_saved(root.name, "records", offset=page["next_offset"], **query)
    assert tail["rows"] == [{"id": 4, field: "strasse"}]
    assert "next_offset" not in tail


@pytest.mark.parametrize(
    "options",
    [
        {"offset": 0.5},
        {"limit": 1.1},
        {"limit": True},
        {"char_offset": 1.5},
        {"fields": "id"},
        {"fields": [None]},
        {"contains": None},
    ],
)
def test_invalid_cursors_and_filters_cannot_silently_change_selection(options):
    rid = save_raw(b'{"id":0}\n{"id":1}\n')
    with pytest.raises(ValueError):
        store.read_saved(rid, "records", **options)


@pytest.mark.parametrize("offset", [0, 2, 3])
def test_character_cursor_requires_the_requested_source_row_to_match(offset):
    rid = save_raw(b'{"name":"skip","other":"hit"}\n{"name":"hit"}\n')
    with pytest.raises(ValueError, match="char_offset"):
        store.read_saved(rid, "records", offset=offset, char_offset=1, fields=["name"], contains="hit")


def test_final_fragment_ends_at_the_last_character_without_another_cursor():
    rid = save_raw('"終🦋"'.encode())
    last = store.read_saved(rid, "records", char_offset=3)
    assert last["json_fragment"] == '"' and last["row_offset"] == 0
    assert "next_offset" not in last and "next_char_offset" not in last
    with pytest.raises(ValueError, match="char_offset"):
        store.read_saved(rid, "records", char_offset=4)


def test_empty_filter_page_advances_exactly_one_scan_window():
    miss = b'{"v":"no"}\n'
    rid = save_raw(miss * 10_000 + b'{"v":"hit1"}\n' + miss * 9998 + b'{"v":"hit2"}\n{"v":"hit3"}')
    start = store.read_saved(rid, "records", contains="hit")
    assert start["rows"] == [] and start["next_offset"] == 10_000
    middle = store.read_saved(rid, "records", offset=start["next_offset"], contains="hit")
    assert middle["rows"] == [{"v": "hit1"}, {"v": "hit2"}] and middle["next_offset"] == 20_000
    end = store.read_saved(rid, "records", offset=middle["next_offset"], limit=1, contains="hit")
    assert end["rows"] == [{"v": "hit3"}] and "next_offset" not in end


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_sparse_seeks_at_block_edges_and_unterminated_tail(monkeypatch, delta):
    monkeypatch.setattr(store, "INDEX_BLOCK_BYTES", 31)
    rows = ["x" * (28 + delta), "🌊" * 30, None, 0, [False], {"last": "終\u2028端"}]
    data = "\n".join(map(store.encode, rows)).replace("null\n", "null\r\n").encode()
    rid = save_raw(data)
    for offset in (3, 1, 0, 4, 2, 5, 6, 7):
        page = store.read_saved(rid, "records", offset=offset, limit=1)
        assert page["total"] == len(rows) and page["rows"] == rows[offset : offset + 1]
        assert page.get("next_offset") == (offset + 1 if offset + 1 < len(rows) else None)


def test_row_bytes_and_reply_characters_have_separate_limits(monkeypatch):
    monkeypatch.setattr(store, "REPLY_CHARS", 8)
    monkeypatch.setattr(store, "MAX_LINE", 27)
    rid = save_raw('"🌊🌊🌊🌊🌊🌊"\n"abcdefg"\n"🌊🌊🌊🌊🌊🌊x"\n'.encode())
    page = store.read_saved(rid, "records")
    assert page["rows"] == ["🌊" * 6] and page["next_offset"] == 1
    chunk = store.read_saved(rid, "records", offset=1)
    assert chunk["json_fragment"] == '"abc' and chunk["next_char_offset"] == 4
    with pytest.raises(ValueError, match="oversized"):
        store.read_saved(rid, "records", offset=2, contains="absent")


@pytest.mark.parametrize(
    "bad_row",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b'{"x":', id="truncated"),
        pytest.param(b'{"x":1}{"y":2}', id="multiple"),
        pytest.param(b'{"item":{"x":1,"x":2}}', id="duplicate"),
        pytest.param(b'{"x":NaN}', id="nan"),
        pytest.param(b'{"x":-Infinity}', id="infinite"),
        pytest.param(b'{"x":1e999}', id="overflow"),
        pytest.param(b'{"x":"\xed\xa0\x80"}', id="invalid-utf8"),
        pytest.param(rb'{"x":["\ud800"]}', id="unpaired-value"),
        pytest.param(rb'{"\udcff":1}', id="unpaired-key"),
        pytest.param('{"x":1}'.encode("utf-16-le"), id="utf16"),
        pytest.param(b"[" * 2000 + b"]" * 2000, id="too-deep"),
    ],
)
def test_invalid_rows_cannot_hide_behind_projection_and_filtering(bad_row):
    rid = save_raw(b'{"id":0}\n' + bad_row + b'\n{"id":2}\n')
    with pytest.raises(ValueError, match="offset 1"):
        store.read_saved(rid, "records", fields=["id"], contains="2")


def test_valid_escaped_unicode_and_large_integers_keep_their_values():
    rid = save_raw(rb'{"pair":"\ud83c\udf0a","literal":"\\ud800","n":12345678901234567890123}')
    page = store.read_saved(rid, "records", contains="🌊")
    assert page["rows"] == [{"pair": "🌊", "literal": r"\ud800", "n": 12345678901234567890123}]


@pytest.mark.parametrize("field,bad", [("rows", True), ("rows", 1.0), ("bytes", 2.0), ("sha256", [])])
def test_invalid_receipt_types_cannot_reuse_verified_positions(monkeypatch, field, bad):
    monkeypatch.setattr(store, "INDEX_BLOCK_BYTES", 2)
    rid = save_raw(b"0\n")
    assert store.read_saved(rid, "records")["rows"] == [0]
    root = store.run_path(rid)
    sections = store.load_index(root)["sections"]
    sections["records"][field] = bad
    store.save_index(root, {}, sections)
    with pytest.raises(ValueError):
        store.read_saved(rid, "records")


@pytest.mark.parametrize("override", [{"rows": 2}, {"sha256": "0" * 64}])
def test_empty_page_still_verifies_count_and_digest(override):
    rid = save_raw(b"1\n", **override)
    with pytest.raises(ValueError, match="changed"):
        store.read_saved(rid, "records", offset=100)


@pytest.mark.parametrize("section", ["", "records"])
def test_mismatched_index_cannot_redirect_a_cursor(section):
    root = store.run_path(save_raw(b"0\n"))
    index = store.load_index(root)
    index["run_id"] = store.start_run().name
    (root / "index.json").write_text(json.dumps(index), encoding="utf-8")
    with pytest.raises(ValueError, match="run ID"):
        store.load_index(root)
    with pytest.raises(ValueError, match="run ID"):
        store.read_saved(root.name, section)


@pytest.mark.parametrize(
    "index",
    [
        None,
        [],
        {},
        {"sections": None},
        {"sections": []},
        {"sections": {"records": None}},
        {"sections": {"records": []}},
        {"sections": {}, "run_id": None},
        {"sections": {}, "strict": "no"},
        {"sections": {}, "url": ["wrong"]},
    ],
)
def test_load_and_brief_reject_invalid_index_shapes(index):
    root = store.start_run()
    (root / "index.json").write_text(json.dumps(index), encoding="utf-8")
    with pytest.raises(ValueError, match="index|receipt|run ID"):
        store.load_index(root)
    with pytest.raises(ValueError, match="index|receipt|run ID"):
        store.brief(index)


@pytest.mark.parametrize(
    "raw",
    [b"{", b"\xff", b'{"sections":{},"sections":{}}', b'{"sections":{},"count":NaN}'],
)
def test_index_decode_errors_identify_the_index(raw):
    root = store.start_run()
    (root / "index.json").write_bytes(raw)
    with pytest.raises(ValueError, match="index"):
        store.load_index(root)


@pytest.mark.parametrize(
    "field,bad",
    [
        ("rows", None),
        ("bytes", None),
        ("path", None),
        ("sha256", None),
        ("rows", -1),
        ("bytes", False),
        ("path", ""),
        ("path", 12),
        ("sha256", "z" * 64),
    ],
)
def test_all_receipts_are_validated_even_outside_the_requested_page(field, bad):
    root = store.run_path(save_raw(b"1\n"))
    index = store.load_index(root)
    extra = index["sections"]["other"] = dict(index["sections"]["records"])
    if bad is None:
        del extra[field]
    else:
        extra[field] = bad
    (root / "index.json").write_text(json.dumps(index), encoding="utf-8")
    with pytest.raises(ValueError, match=field):
        store.load_index(root)
    with pytest.raises(ValueError, match=field):
        store.brief(index, limit=1)


def test_missing_section_file_reports_a_changed_result():
    rid = save_raw(b"0\n")
    (store.run_path(rid) / "records.jsonl").unlink()
    with pytest.raises(ValueError, match="changed"):
        store.read_saved(rid, "records")


def test_verified_stream_can_rewind_but_detects_modification_on_exit():
    root = store.run_path(save_raw(b"0\n1\n"))
    receipt = store.load_index(root)["sections"]["records"]
    path = store._section_path(root, receipt)
    with pytest.raises(ValueError, match="changed during read"):
        with store._positioned_reader(path, receipt, 0, verify_full=True) as (stream, first):
            assert first == 0 and stream.read() == b"0\n1\n"
            stream.seek(0)
            assert stream.readline() == b"0\n"
            with path.open("ab") as writer:
                writer.write(b"2\n")
