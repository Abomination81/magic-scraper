import hashlib
import io
import json
import sqlite3

import pytest
from magic_scraper.jsondoc import JSONDocumentRequest, extract_jsondocuments
from magic_scraper.jsondoc_reader import Reader
from magic_scraper.jsondoc_spec import JSONDocumentProblem
from magic_scraper.archives import ArchiveRequest, extract_archives
from test_delimited import acquire, rows
from test_file_batch import attachment_site as attachment_site
from browser_file_fixture import file_site as file_site
from test_tar import bundle


def request(source="unused", **kw):
    return JSONDocumentRequest(source_dir=str(source), **kw)


class Fragmented(io.BytesIO):
    def read(self, size=-1):
        assert 0 <= size <= 65536
        return super().read(min(size, 7))


def test_nested_selection_original_bytes_exact_numbers_and_unicode():
    data = ' {"before":[{},[false,null]],"a/b~c":{"data":[1.00,-0,1e+400,9007199254740993,{"$number":"1.00"},"é😀\u2028\u2029\u0085 ] \\"" ]},"after":{"ok":true}} \r\n'.encode()
    req = request(mode="array_items", array_pointer="/a~1b~0c/data")
    reader = Reader(Fragmented(data), "key", req)
    values = list(reader)
    assert len(values) == 6
    assert [v["number_tokens"][0]["lexeme"] for v in values[:4]] == [
        "1.00",
        "-0",
        "1e+400",
        "9007199254740993",
    ]
    assert values[4]["record"] == {"$object": [["$number", "1.00"]]}
    for i, v in enumerate(values):
        source = v["_source"]
        assert source["pointer"] == f"/a~1b~0c/data/{i}"
        assert data[source["byte_start"] : source["byte_end"]] == v["raw_json"].encode()
        assert hashlib.sha256(v["raw_json"].encode()).hexdigest() == source["item_sha256"]
    assert (
        reader.receipt["bytes"] == len(data) and reader.receipt["sha256"] == hashlib.sha256(data).hexdigest()
    )


@pytest.mark.parametrize("data", [b"{}", b"[]", b"null", b"true", b"false", b'"text"', b"1", b"1.2300"])
def test_document_all_root_shapes_and_whitespace(data):
    raw = b" \r\n" + data + b"\t "
    reader = Reader(Fragmented(raw), "key", request())
    values = list(reader)
    assert (
        len(values) == 1
        and values[0]["raw_json"].encode() == data
        and values[0]["_source"]["byte_start"] == 3
    )
    assert reader.receipt["bytes"] == len(raw)


@pytest.mark.parametrize(
    "raw,options",
    [
        (b"[1,]", {}),
        (b"[1", {}),
        (b"[1] true", {}),
        (b"[1 2]", {}),
        (b'[{"a":1,"\\u0061":2}]', {}),
        (b"[01]", {}),
        (b"[NaN]", {}),
        (b"[truefalse]", {}),
        (b'["\\ud800"]', {}),
        (b'["\xff"]', {}),
        (b"\xef\xbb\xbf[1]", {}),
        (b"[] []", {}),
        (b"[}", {}),
        (b"", {}),
        (b'{"data":[],"data":[]}', {"array_pointer": "/data"}),
        (b'{"data":[],"bad":{"x":1,"x":2}}', {"array_pointer": "/data"}),
        (b'{"data":[],"bad":[1,]}', {"array_pointer": "/data"}),
        (b'{"data":[],"bad":"\\ud800"}', {"array_pointer": "/data"}),
        (b'{"else":[]}', {"array_pointer": "/data"}),
        (b'{"data":{}}', {"array_pointer": "/data"}),
    ],
)
def test_malformed_document_or_unselected_wrapper_never_completes(raw, options):
    reader = Reader(Fragmented(raw), "key", request(mode="array_items", **options))
    with pytest.raises(JSONDocumentProblem):
        list(reader)
    assert reader.receipt is None


@pytest.mark.parametrize(
    "raw,options,reason",
    [
        (b"[[1]]", dict(max_depth=1), "json_depth_budget"),
        (b'[{"long":"abcdef"}]', dict(max_token_bytes=4), "json_token_byte_budget"),
        (b"[1234567]", dict(max_token_bytes=4), "json_token_byte_budget"),
        (b'[{"x":1234567}]', dict(max_token_bytes=4), "json_token_byte_budget"),
        (b'[{"a":1}]', dict(max_item_bytes=4), "json_item_byte_budget"),
        (b"[1,2,3]", dict(max_scan_tokens=3), "json_scan_token_budget"),
        (b'{"one":1,"data":[]}', dict(array_pointer="/data", max_scope_keys=1), "json_scope_key_budget"),
        (
            b'{"long":1,"data":[]}',
            dict(array_pointer="/data", max_scope_key_bytes=3),
            "json_scope_key_budget",
        ),
        (b'[{"x":1}]', dict(max_tokens=2), "json_token_count_budget"),
    ],
)
def test_parser_limits_stop_before_unbounded_accumulation(raw, options, reason):
    reader = Reader(io.BytesIO(raw), "key", request(mode="array_items", **options))
    with pytest.raises(JSONDocumentProblem, match=reason):
        list(reader)


def test_streamed_unselected_arrays_do_not_materialize_whole_wrapper():
    import tracemalloc

    raw = b'{"unused":[' + b"1," * 100002 + b'1],"data":[{"id":1}],"tail":null}'
    reader = Reader(
        io.BytesIO(raw), "key", request(mode="array_items", array_pointer="/data", max_item_bytes=64)
    )
    tracemalloc.start()
    try:
        values = list(reader)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert [v["record"] for v in values] == [{"id": 1}] and reader.receipt["bytes"] == len(raw)
    assert peak < 2 * 1024**2


async def test_10003_records_resume_replay_and_dataset_projection(attachment_site, tmp_path):
    from magic_scraper.reconcile import ReconcileRequest, reconcile

    data = {"metadata": {"n": 10003}, "data": [{"id": i, "text": f"row {i} café"} for i in range(10003)]}
    raw = json.dumps(data, ensure_ascii=False, indent=1).encode()
    source = await acquire(attachment_site, tmp_path, raw, "export.json")
    out = tmp_path / "json"
    req = request(source, mode="array_items", array_pointer="/data", max_rows_per_run=226)
    first = extract_jsondocuments(req, out)
    assert not first["accepted"] and first["rows"] == 226
    prefix = (out / "records.jsonl").read_bytes()
    req.max_rows_per_run = 20000
    final = extract_jsondocuments(req, out)
    assert final["accepted"] and final["rows"] == 10003 and final["items_replayed_this_run"] == 226
    assert (out / "records.jsonl").read_bytes().startswith(prefix)
    values = rows(out / "records.jsonl")
    assert [v["record"] for v in values] == data["data"]
    stable = final["artifacts"]["dataset"]["sha256"]
    again = extract_jsondocuments(req, out)
    assert (
        again["accepted"] and again["rows_added_this_run"] == 0 and again["items_replayed_this_run"] == 10003
    )
    assert again["artifacts"]["dataset"]["sha256"] == stable
    reference = tmp_path / "expected.jsonl"
    reference.write_text("".join(json.dumps(v) + "\n" for v in data["data"]))
    result = reconcile(
        ReconcileRequest(
            reference={"path": str(reference)}, candidate={"path": str(out)}, require_complete_sources=False
        ),
        tmp_path / "reconcile",
    )
    assert result["accepted"], result
    assert result["inputs"][1]["evidence"]["completion"] == "complete"


async def test_bad_tail_preserves_partial_items_but_never_claims_complete(attachment_site, tmp_path):
    raw = b'{"data":[1,2,3],"after": [false,]}'
    source = await acquire(attachment_site, tmp_path, raw, "export.json")
    out = tmp_path / "json"
    req = request(source, mode="array_items", array_pointer="/data")
    first = extract_jsondocuments(req, out)
    assert not first["accepted"] and first["rows"] == 3 and first["completed_files"] == 0
    assert rows(out / "streams.jsonl")[0]["framing"] is None
    second = extract_jsondocuments(req, out)
    assert not second["accepted"] and second["rows"] == 3 and second["items_replayed_this_run"] == 3


async def test_bom_empty_array_selection_identity_and_budget_resume(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path, b"\xef\xbb\xbf [] \r\n", "empty.json")
    blocked = extract_jsondocuments(request(source, mode="array_items"), tmp_path / "reject")
    assert blocked["reason"] == "json_bom_rejected"
    req = request(source, mode="array_items", bom="allow", require_records=False)
    out = tmp_path / "empty"
    assert extract_jsondocuments(req, out)["accepted"]
    assert extract_jsondocuments(req, out)["accepted"]
    with pytest.raises(ValueError, match="contract changed"):
        extract_jsondocuments(request(source, bom="allow"), out)
    with pytest.raises(ValueError, match="array_pointer"):
        request(array_pointer="/data")


@pytest.mark.parametrize(
    "field,value",
    [
        ("record", {"id": 99}),
        ("raw_json", '{"id":99}'),
        ("byte_start", 0),
        ("pointer", "/wrong/0"),
        ("item_sha256", "0" * 64),
    ],
)
async def test_resealed_records_cannot_override_original_bytes(attachment_site, tmp_path, field, value):
    from magic_scraper.recipes import canonical
    from magic_scraper.batch_spec import digest

    source = await acquire(attachment_site, tmp_path, b' {"data":[{"id":1}]} ', "data.json")
    out = tmp_path / "json"
    req = request(source, mode="array_items", array_pointer="/data")
    assert extract_jsondocuments(req, out)["accepted"]
    with sqlite3.connect(out / "jsondocuments.sqlite3") as db:
        row = json.loads(db.execute("SELECT body FROM items").fetchone()[0])
        if field in ("record", "raw_json"):
            row[field] = value
        else:
            row["_source"][field] = value
        body = canonical(row)
        db.execute("UPDATE items SET body=?,hash=?,bytes=?", (body, digest(body), len(body.encode()) + 1))
        db.execute("UPDATE streams SET chain=?", (digest(hashlib.sha256(b"").hexdigest() + digest(body)),))
    with pytest.raises(ValueError, match="original bytes"):
        extract_jsondocuments(req, out)


async def test_duplicate_tar_names_create_ambiguous_manifest_evidence(attachment_site, tmp_path):
    raw = bundle([("index.json", b'{"file":"same.csv"}'), ("same.csv", b"id\n1\n"), ("same.csv", b"id\n2\n")])
    source = await acquire(attachment_site, tmp_path, raw, "data.tar")
    unpacked = tmp_path / "tar"
    assert extract_archives(ArchiveRequest(source_dir=str(source), tar={}), unpacked)["accepted"]
    out = tmp_path / "json"
    result = extract_jsondocuments(request(unpacked, require_manifest_matches=True), out)
    assert not result["accepted"] and result["member_references"] == {"unresolved": 1}
    ref = rows(out / "member-links.jsonl")[0]
    assert ref["reason"] == "ambiguous_observed_member" and len(ref["matches"]) == 2
    assert [m["ordinal"] for m in ref["matches"]] == [2, 3]
    assert extract_jsondocuments(request(unpacked, require_manifest_matches=True), out)["rows"] == 1


async def test_automatic_archive_json_manifest_edges_and_api_links(file_site, tmp_path):
    from test_archives import bundle as zip_bundle
    from magic_scraper.acquisition import acquire_site
    from magic_scraper.acquisition_spec import AcquisitionRequest

    base, state = file_site
    state["archive_payload"] = zip_bundle(
        [
            ("index.json", json.dumps({"file": "data.csv", "url": base + "/archive-api"}, indent=2).encode()),
            ("data.csv", b"id,value\n1,one\n"),
        ]
    )
    req = AcquisitionRequest.model_validate(
        dict(
            discovery=dict(
                url=base + "/bundle.zip",
                allow_private=True,
                respect_robots=False,
                delay=0,
                max_depth=0,
                conventional_documents=False,
                recover_links=False,
            ),
            archive={},
            jsondocuments={},
            delimited=dict(header="first_row", delimiter=","),
            follow_record_links=True,
        )
    )
    out = tmp_path / "workflow"
    result = await acquire_site(req, out)
    assert result["pipeline_exhausted"], result
    jobs = rows(out / "jobs.jsonl")
    doc = next(j for j in jobs if j["kind"] == "jsondocuments")
    csv = next(j for j in jobs if j["kind"] == "delimited")
    assert doc["result"]["rows"] == 1
    edge = rows(out / "file-links.jsonl")[0]
    assert edge["jsondocuments_job"] == doc["id"] and edge["reader_job"] == csv["id"]
    assert state["hits"]["/archive-api"] > 0
    again = await acquire_site(req, out)
    assert again["requests_this_run"] == again["stages_this_run"] == 0


async def test_partial_json_document_does_not_publish_record_links(file_site, tmp_path):
    from test_archives import bundle as zip_bundle
    from magic_scraper.acquisition import acquire_site
    from magic_scraper.acquisition_spec import AcquisitionRequest

    base, state = file_site
    raw = json.dumps({"data": [{"url": base + "/archive-api"}]}).encode() + b" damaged"
    state["archive_payload"] = zip_bundle([("index.json", raw)])
    req = AcquisitionRequest.model_validate(
        dict(
            discovery=dict(
                url=base + "/bundle.zip",
                allow_private=True,
                respect_robots=False,
                delay=0,
                max_depth=0,
                conventional_documents=False,
                recover_links=False,
            ),
            archive={},
            jsondocuments=dict(mode="array_items", array_pointer="/data"),
            follow_record_links=True,
        )
    )
    out = tmp_path / "workflow"
    result = await acquire_site(req, out)
    assert not result["pipeline_exhausted"]
    child = next(j for j in rows(out / "jobs.jsonl") if j["kind"] == "jsondocuments")
    assert child["result"]["rows"] == 1 and not child["result"]["accepted"]
    assert not state["hits"]["/archive-api"]


async def test_output_limits_raise_without_losing_atomic_prefix(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path, b'[{"id":1},{"id":2},{"id":3}]', "export.json")
    out = tmp_path / "json"
    req = request(source, mode="array_items", max_output_bytes=500)
    first = extract_jsondocuments(req, out)
    assert not first["accepted"] and first["reason"] == "json_output_byte_budget" and first["rows"] == 1
    prefix = (out / "records.jsonl").read_bytes()
    req.max_output_bytes = 50000
    done = extract_jsondocuments(req, out)
    assert done["accepted"] and done["rows"] == 3 and (out / "records.jsonl").read_bytes().startswith(prefix)


async def test_deleted_completed_framing_is_not_repaired_silently(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path, b"[1,2]", "export.json")
    out = tmp_path / "json"
    req = request(source, mode="array_items")
    assert extract_jsondocuments(req, out)["accepted"]
    with sqlite3.connect(out / "jsondocuments.sqlite3") as db:
        db.execute("UPDATE streams SET framing='',framing_hash=''")
    with pytest.raises(ValueError, match="completion framing"):
        extract_jsondocuments(req, out)


async def test_jsonl_also_preserves_duplicate_tar_manifest_matches(attachment_site, tmp_path):
    from magic_scraper.jsonl import JSONLinesRequest, extract_jsonlines

    raw = bundle(
        [("index.jsonl", b'{"file":"same.csv"}\n'), ("same.csv", b"id\n1\n"), ("same.csv", b"id\n2\n")]
    )
    source = await acquire(attachment_site, tmp_path, raw, "data.tar")
    unpacked = tmp_path / "tar"
    assert extract_archives(ArchiveRequest(source_dir=str(source), tar={}), unpacked)["accepted"]
    out = tmp_path / "jsonl"
    req = JSONLinesRequest(source_dir=str(unpacked), require_manifest_matches=True)
    result = extract_jsonlines(req, out)
    assert not result["accepted"] and result["member_references"] == {"unresolved": 1}
    assert len(rows(out / "member-links.jsonl")[0]["matches"]) == 2
    assert extract_jsonlines(req, out)["rows"] == 1


async def test_completed_framing_corruption_and_oversize_metadata_fail(attachment_site, tmp_path):
    from magic_scraper.batch_spec import digest

    source = await acquire(attachment_site, tmp_path, b"[1]", "export.json")
    out = tmp_path / "json"
    req = request(source, mode="array_items")
    assert extract_jsondocuments(req, out)["accepted"]
    with sqlite3.connect(out / "jsondocuments.sqlite3") as db:
        original = db.execute("SELECT framing FROM streams").fetchone()[0]
        bad = json.loads(original)
        bad["tokens"] += 1
        raw = json.dumps(bad, separators=(",", ":"), sort_keys=True)
        db.execute("UPDATE streams SET framing=?,framing_hash=?", (raw, digest(raw)))
    with pytest.raises(ValueError, match="completion differs"):
        extract_jsondocuments(req, out)
    with sqlite3.connect(out / "jsondocuments.sqlite3") as db:
        db.execute("UPDATE streams SET framing=?,framing_hash=?", ("x" * 4000001, digest("x" * 4000001)))
    with pytest.raises(ValueError, match="metadata exceeds bound"):
        extract_jsondocuments(req, out)


def test_pointer_can_select_array_inside_array_and_missing_pointer_is_explicit():
    req = request(mode="array_items", array_pointer="/0/data")
    reader = Reader(Fragmented(b'[{"data":[1,2]},{"ignored":3}]'), "key", req)
    assert [r["record"] for r in reader] == [1, 2] and reader.receipt
    reader = Reader(
        io.BytesIO(b'[{"data":[1,2]}]'), "key", request(mode="array_items", array_pointer="/00/data")
    )
    with pytest.raises(JSONDocumentProblem, match="pointer_not_found"):
        list(reader)


def test_large_single_token_stops_with_bounded_read_ahead():
    reader = Reader(
        io.BytesIO(b'["' + b"x" * 2000000 + b'"]'), "key", request(mode="array_items", max_token_bytes=128)
    )
    with pytest.raises(JSONDocumentProblem, match="token_byte_budget"):
        list(reader)
    assert reader.input.offset == 130 and reader.input.bytes == 65536
