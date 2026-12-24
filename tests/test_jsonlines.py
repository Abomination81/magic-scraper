import hashlib
import json
import pytest
from browser_file_fixture import file_site as file_site
from magic_scraper.jsonl import JSONLinesRequest, extract_jsonlines
from magic_scraper.archives import ArchiveRequest, extract_archives
from test_delimited import acquire, rows
from test_archives import bundle
from test_file_batch import attachment_site as attachment_site


def request(source, **kwargs):
    return JSONLinesRequest(source_dir=str(source), **kwargs)


async def test_precise_json_values_original_lines_and_resumable_records(attachment_site, tmp_path):
    data = b"".join(
        (json.dumps({"id": i, "text": f"row {i} café"}, ensure_ascii=False) + "\n").encode()
        for i in range(10003)
    )
    source = await acquire(attachment_site, tmp_path, data, "export.jsonl")
    out = tmp_path / "jsonl"
    req = request(source, max_rows_per_run=226)
    first = extract_jsonlines(req, out)
    assert not first["accepted"] and first["rows"] == 226 and first["reason"] == "json_row_budget"
    prefix = (out / "records.jsonl").read_bytes()
    req.max_rows_per_run = 20000
    final = extract_jsonlines(req, out)
    assert final["accepted"] and final["rows"] == final["lines"] == 10003
    assert final["lines_replayed_this_run"] == 226 and (out / "records.jsonl").read_bytes().startswith(prefix)
    values = rows(out / "records.jsonl")
    assert [v["record"]["id"] for v in values] == list(range(10003))
    assert b"".join(v["raw_line"].encode() for v in values) == data
    saved = (out / "records.jsonl").read_bytes()
    again = extract_jsonlines(req, out)
    assert (
        again["accepted"] and again["lines_added_this_run"] == 0 and again["lines_replayed_this_run"] == 10003
    )
    assert (out / "records.jsonl").read_bytes() == saved


async def test_numbers_never_round_and_tag_collisions_are_disambiguated(attachment_site, tmp_path):
    raw = b'{"small":1,"large":9007199254740993,"decimal":1.2300,"overflow":1e400,"negative":-0,"literal":{"$number":"1e400"},"a/b~c":[true,null,2E-999]}\r\n'
    source = await acquire(attachment_site, tmp_path, raw, "data.ndjson")
    out = tmp_path / "parsed"
    assert extract_jsonlines(request(source), out)["accepted"]
    value = rows(out / "records.jsonl")[0]
    assert value["record"]["small"] == 1
    for field, expected in [
        ("large", "9007199254740993"),
        ("decimal", "1.2300"),
        ("overflow", "1e400"),
        ("negative", "-0"),
    ]:
        assert value["record"][field] == {"$number": expected}
    assert value["record"]["literal"] == {"$object": [["$number", "1e400"]]}
    assert value["record"]["literal"] != value["record"]["overflow"]
    tokens = {v["pointer"]: v["lexeme"] for v in value["number_tokens"]}
    assert "/literal/$number" not in tokens and tokens["/a~1b~0c/2"] == "2E-999"
    assert value["raw_line"].encode() == raw and value["_source"]["byte_end"] == len(raw)
    assert value["_source"]["line_sha256"] == hashlib.sha256(raw).hexdigest()


async def test_all_json_roots_blank_lines_bom_and_offsets(attachment_site, tmp_path):
    data = b'\xef\xbb\xbf{"a":1}\r\n  \nnull\n[true,2]\n"hello"\n3\nfalse'
    source = await acquire(attachment_site, tmp_path, data, "data.jsonl")
    out = tmp_path / "parsed"
    blocked = extract_jsonlines(request(source), out)
    assert not blocked["accepted"] and blocked["reason"] == "jsonl_bom_rejected"
    with pytest.raises(ValueError, match="contract changed"):
        extract_jsonlines(request(source, bom="allow", blank_lines="preserve"), out)
    out = tmp_path / "allowed"
    result = extract_jsonlines(request(source, bom="allow", blank_lines="preserve"), out)
    assert result["accepted"] and result["rows"] == 6 and result["lines"] == 7 and result["blank_lines"] == 1
    assert [r["record"] for r in rows(out / "records.jsonl")] == [
        {"a": 1},
        None,
        [True, 2],
        "hello",
        3,
        False,
    ]
    lines = rows(out / "lines.jsonl")
    assert b"".join(r["raw_line"].encode() for r in lines) == data
    assert all(a["_source"]["byte_end"] == b["_source"]["byte_start"] for a, b in zip(lines, lines[1:]))


@pytest.mark.parametrize(
    "raw,reason",
    [
        (b'{"a":1,"a":2}', "duplicate_json_key"),
        (b'{"a":1,"\\u0061":2}', "duplicate_json_key"),
        (b"NaN", "nonfinite_json_literal"),
        (b"Infinity", "nonfinite_json_literal"),
        (b"1 2", "malformed_json_line"),
        (b'{"x":', "malformed_json_line"),
        (b"\xff", "invalid_utf8_line"),
        (b'"\\ud800"', "unpaired_unicode_surrogate"),
        (b"", "blank_json_line"),
    ],
)
async def test_invalid_lines_keep_committed_prefix(attachment_site, tmp_path, raw, reason):
    data = b'{"good":1}\n' + raw + b'\n{"later":2}\n'
    source = await acquire(attachment_site, tmp_path, data, "data.jsonl")
    out = tmp_path / "parsed"
    result = extract_jsonlines(request(source), out)
    assert not result["accepted"] and result["rows"] == 1 and result["reason"] == reason
    assert rows(out / "records.jsonl")[0]["record"] == {"good": 1}


@pytest.mark.parametrize(
    "limits,reason",
    [
        ({"max_depth": 1}, "json_depth_budget"),
        ({"max_tokens": 5}, "json_token_count_budget"),
        ({"max_token_bytes": 4}, "json_token_byte_budget"),
        ({"max_line_bytes": 10}, "json_line_byte_budget"),
        ({"max_record_bytes": 128}, "json_record_byte_budget"),
        ({"max_batch_bytes": 128}, "json_batch_byte_budget"),
        ({"max_output_bytes": 128}, "json_output_byte_budget"),
    ],
)
async def test_resource_stops_resume_with_larger_limits(attachment_site, tmp_path, limits, reason):
    source = await acquire(attachment_site, tmp_path, b'{"first":{"second":"value"},"n":2}\n', "data.jsonl")
    out = tmp_path / "parsed"
    first = extract_jsonlines(request(source, **limits), out)
    assert not first["accepted"] and first["reason"] == reason
    assert extract_jsonlines(request(source), out)["accepted"]


async def test_observed_manifest_paths_ambiguity_missing_escape_and_size(attachment_site, tmp_path):
    values = [
        {"file": "data/records.csv", "bytes": 4},
        {"file": "../data/records.csv", "bytes": 4},
        {"file": "ambiguous.csv", "bytes": 4},
        {"file": "missing.csv", "bytes": 4},
        {"file": "../../escape.csv", "bytes": 4},
        {"file": "/tmp/private.csv", "bytes": 4},
        {"file": "data/records.csv", "bytes": 99},
    ]
    data = ("\n".join(map(json.dumps, values)) + "\n").encode()
    source = await acquire(
        attachment_site,
        tmp_path,
        bundle(
            [
                ("manifest/index.jsonl", data),
                ("data/records.csv", b"1,2\n"),
                ("ambiguous.csv", b"3,4\n"),
                ("manifest/ambiguous.csv", b"5,6\n"),
            ]
        ),
        "archive.zip",
    )
    unpacked, out = tmp_path / "unpacked", tmp_path / "parsed"
    assert extract_archives(ArchiveRequest(source_dir=str(source)), unpacked)["accepted"]
    result = extract_jsonlines(request(unpacked, manifest_bytes_field="/bytes"), out)
    assert (
        result["accepted"]
        and result["rows"] == 7
        and result["member_references"] == {"resolved": 2, "unresolved": 5}
    )
    links = rows(out / "member-links.jsonl")
    assert [r["reason"] for r in links] == [
        "unique_observed_member",
        "unique_observed_member",
        "ambiguous_observed_member",
        "missing_observed_member",
        "unsafe_or_nonrelative_reference",
        "unsafe_or_nonrelative_reference",
        "declared_member_size_mismatch",
    ]
    assert links[0]["target"]["member"] == links[1]["target"]["member"]
    assert (
        extract_jsonlines(request(unpacked, manifest_bytes_field="/bytes"), out)["lines_replayed_this_run"]
        == 7
    )


async def test_reconciliation_and_resealed_companion_corruption(attachment_site, tmp_path):
    import sqlite3
    from magic_scraper.reconcile import ReconcileRequest, reconcile
    from magic_scraper.recipes import canonical

    source = await acquire(attachment_site, tmp_path, b'{"id":1,"value":"exact"}\n', "data.jsonl")
    out = tmp_path / "out"
    assert extract_jsonlines(request(source), out)["accepted"]
    ref = tmp_path / "ref.jsonl"
    ref.write_text('{"id":1,"value":"exact"}\n')
    req = ReconcileRequest(
        reference={"path": str(ref)}, candidate={"path": str(out)}, require_complete_sources=False
    )
    assert reconcile(req, tmp_path / "compare")["accepted"]
    report = json.loads((out / "report.json").read_text())
    altered = rows(out / "streams.jsonl")
    altered[0]["lines"] = 999
    raw = (canonical(altered[0]) + "\n").encode()
    (out / "streams.jsonl").write_bytes(raw)
    report["artifacts"]["streams"].update(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    (out / "report.json").write_text(json.dumps(report))
    with sqlite3.connect(out / "jsonlines.sqlite3") as db:
        db.execute("UPDATE meta SET value=? WHERE key='report'", (canonical(report),))
    broken = reconcile(req, tmp_path / "broken")
    assert not broken["accepted"] and "catalog disagrees" in broken["reason"]


async def test_process_death_resumes_atomic_committed_lines(attachment_site, tmp_path):
    import subprocess
    import sys
    import sqlite3

    data = b"".join((json.dumps({"id": i}) + "\n").encode() for i in range(1003))
    source = await acquire(attachment_site, tmp_path, data, "data.jsonl")
    out = tmp_path / "out"
    script = """import os,sys
import magic_scraper.jsonl as mod
original=mod.read_lines
def interrupted(*args,**kwargs):
    for i,row in enumerate(original(*args,**kwargs)):
        if i==450:os._exit(17)
        yield row
mod.read_lines=interrupted
mod.extract_jsonlines(mod.JSONLinesRequest(source_dir=sys.argv[1],batch_lines=64),sys.argv[2])
"""
    killed = subprocess.run(
        [sys.executable, "-c", script, str(source), str(out)], capture_output=True, timeout=30
    )
    assert killed.returncode == 17, killed.stderr.decode()
    with sqlite3.connect(out / "jsonlines.sqlite3") as db:
        committed = db.execute("SELECT body FROM lines ORDER BY ordinal").fetchall()
    assert len(committed) == 448
    result = extract_jsonlines(request(source), out)
    assert result["accepted"] and result["rows"] == 1003 and result["lines_replayed_this_run"] == 448
    assert [json.loads(raw) for (raw,) in committed] == rows(out / "records.jsonl")[:448]


async def test_resealed_transformation_rejected_and_original_change_detected(attachment_site, tmp_path):
    import sqlite3
    from magic_scraper.recipes import canonical
    from magic_scraper.batch_spec import digest

    source = await acquire(attachment_site, tmp_path, b'{"id":1}\n', "data.jsonl")
    out = tmp_path / "out"
    assert extract_jsonlines(request(source), out)["accepted"]
    with sqlite3.connect(out / "jsonlines.sqlite3") as db:
        body = json.loads(db.execute("SELECT body FROM lines").fetchone()[0])
        body["record"]["id"] = 2
        raw = canonical(body)
        db.execute("UPDATE lines SET body=?,hash=?,bytes=?", (raw, digest(raw), len(raw.encode()) + 1))
        db.execute("UPDATE streams SET chain=?", (digest(hashlib.sha256(b"").hexdigest() + digest(raw)),))
    with pytest.raises(ValueError, match="original-line evidence"):
        extract_jsonlines(request(source), out)


async def test_manifest_hash_lists_aliases_and_reference_budgets(attachment_site, tmp_path):
    target = b"a,b\n1,2\n"
    value = {"files": ["data.csv", "missing.csv"], "sha": hashlib.sha256(target).hexdigest()}
    raw = (json.dumps(value) + "\n").encode()
    source = await acquire(
        attachment_site,
        tmp_path,
        bundle([("a.jsonl", raw), ("b.jsonl", raw), ("data.csv", target)]),
        "archive.zip",
    )
    unpacked, out = tmp_path / "archive", tmp_path / "out"
    assert extract_archives(ArchiveRequest(source_dir=str(source)), unpacked)["accepted"]
    req = request(
        unpacked, manifest_fields=["/files"], manifest_sha256_field="/sha", max_references_per_line=3
    )
    first = extract_jsonlines(req, out)
    assert not first["accepted"] and first["reason"] == "manifest_reference_budget"
    req.max_references_per_line = 10
    done = extract_jsonlines(req, out)
    assert (
        done["accepted"]
        and done["rows"] == 1
        and done["member_references"] == {"resolved": 2, "unresolved": 2}
    )
    assert len(rows(out / "associations.jsonl")) == 3
    links = rows(out / "member-links.jsonl")
    assert {r["manifest"]["name"] for r in links} == {"a.jsonl", "b.jsonl"}
    required = extract_jsonlines(
        request(unpacked, manifest_fields=["/files"], require_manifest_matches=True), tmp_path / "required"
    )
    assert not required["accepted"] and required["reason"] == "manifest_references_unresolved"


async def test_optional_empty_and_blank_only_exports(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path, b" \n\t\r\n", "data.jsonl")
    result = extract_jsonlines(
        request(source, blank_lines="preserve", require_records=False), tmp_path / "out"
    )
    assert result["accepted"] and result["rows"] == 0 and result["blank_lines"] == 2


def test_original_json_url_paths_ignore_keys_and_numeric_markers():
    from magic_scraper.jsonl_reader import line_value, url_values

    data = b'{"https://key.invalid":1e400,"$number":"https://real.test/api","nested":{"a/b":"https://real.test/next"}}'
    value = line_value(data, "a" * 64, 1, 0, request("unused"))["record"]
    assert list(url_values(value)) == [
        ("https://real.test/api", "/$number"),
        ("https://real.test/next", "/nested/a~1b"),
    ]


def test_manifest_pointers_traverse_original_objects_but_never_numeric_tags():
    from magic_scraper.jsonl_reader import line_value
    from magic_scraper.manifest_links import at
    from magic_scraper.recipes import MISSING

    raw = b'{"value":1.2,"literal":{"$number":"a.csv"},"escaped":{"$object":{"file":"b.csv"}}}'
    value = line_value(raw, "a" * 64, 1, 0, request("unused"))["record"]
    assert at(value, "/value/$number") is MISSING
    assert at(value, "/literal/$number") == "a.csv"
    assert at(value, "/escaped/$object/file") == "b.csv"


@pytest.mark.parametrize("path", ["/records.jsonl", "/jsonlines-file"])
async def test_automatic_jsonlines_url_or_mime(file_site, tmp_path, path):
    from magic_scraper.acquisition import acquire_site
    from magic_scraper.acquisition_spec import AcquisitionRequest

    base, state = file_site
    state["rows"] = 11
    req = AcquisitionRequest.model_validate(
        dict(
            discovery=dict(
                url=base + path,
                allow_private=True,
                respect_robots=False,
                delay=0,
                max_depth=0,
                conventional_documents=False,
                recover_links=False,
            ),
            jsonlines={},
            follow_record_links=False,
        )
    )
    out = tmp_path / "workflow"
    result = await acquire_site(req, out)
    jobs = rows(out / "jobs.jsonl")
    job = next(j for j in jobs if j["kind"] == "jsonlines")
    assert result["pipeline_exhausted"] and job["result"]["rows"] == 11
    before = dict(state["hits"])
    again = await acquire_site(req, out)
    assert again["requests_this_run"] == again["stages_this_run"] == 0 and before == dict(state["hits"])


async def test_automatic_archive_manifest_edges_and_record_api_links(file_site, tmp_path):
    from magic_scraper.acquisition import acquire_site
    from magic_scraper.acquisition_spec import AcquisitionRequest

    base, state = file_site
    manifest_data = (json.dumps({"file": "data.csv", "url": base + "/archive-api"}) + "\n").encode()
    state["archive_payload"] = bundle([("index.jsonl", manifest_data), ("data.csv", b"id,value\n1,one\n")])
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
            jsonlines={},
            delimited=dict(header="first_row", delimiter=","),
            follow_record_links=True,
        )
    )
    out = tmp_path / "workflow"
    result = await acquire_site(req, out)
    assert result["pipeline_exhausted"], result
    jobs = rows(out / "jobs.jsonl")
    csv = next(j for j in jobs if j["kind"] == "delimited")
    edges = rows(out / "file-links.jsonl")
    assert len(edges) == 1 and edges[0]["status"] == "resolved" and edges[0]["reader_job"] == csv["id"]
    assert state["hits"]["/archive-api"] > 0
    assert any(j["result"].get("records") == 3 for j in jobs)
    before = dict(state["hits"])
    again = await acquire_site(req, out)
    assert again["requests_this_run"] == again["stages_this_run"] == 0 and before == dict(state["hits"])
    assert rows(out / "file-links.jsonl") == edges


async def test_automatic_popup_jsonlines_preserves_login_and_prefix(file_site, tmp_path):
    from pathlib import Path
    from magic_scraper.acquisition import acquire_site
    from magic_scraper.acquisition_spec import AcquisitionRequest
    from test_browser_files import request as browser_request, profile

    base, state = file_site
    state["rows"] = 311
    state["require_cookie"] = True
    profiles = tmp_path / "profiles"
    profile(base, profiles)
    req = AcquisitionRequest.model_validate(
        dict(
            discovery=dict(
                url=base + "/popup-jsonlines",
                allow_private=True,
                respect_robots=False,
                delay=0,
                max_depth=0,
                conventional_documents=False,
                recover_links=False,
                access_profile="file-fixture",
                profiles_dir=str(profiles),
            ),
            browser_jobs=[
                browser_request(base + "/popup-jsonlines", settle_timeout=2, timeout=10).model_dump(
                    exclude_unset=True
                )
            ],
            jsonlines=dict(max_rows_per_run=226),
            follow_record_links=False,
        )
    )
    out = tmp_path / "workflow"
    first = await acquire_site(req, out)
    job = next(j for j in rows(out / "jobs.jsonl") if j["kind"] == "jsonlines")
    assert not first["pipeline_exhausted"] and job["result"]["rows"] == 226
    prefix = Path(job["artifacts"]["dataset"]["path"]).read_bytes()
    req.jsonlines.max_rows_per_run = 10000
    final = await acquire_site(req, out)
    job = next(j for j in rows(out / "jobs.jsonl") if j["kind"] == "jsonlines")
    assert final["pipeline_exhausted"] and job["result"]["rows"] == 311
    assert Path(job["artifacts"]["dataset"]["path"]).read_bytes().startswith(prefix)
    assert state["denied"] == 0 and first["requests_this_run"] + final["requests_this_run"] == sum(
        state["hits"].values()
    )
    again = await acquire_site(req, out)
    assert again["requests_this_run"] == again["stages_this_run"] == 0


async def test_failed_initialization_rolls_back_inventory(attachment_site, tmp_path, monkeypatch):
    import sqlite3
    import magic_scraper.jsonl as mod

    source = await acquire(attachment_site, tmp_path, b'{"id":1}\n', "data.jsonl")
    out = tmp_path / "out"
    original = mod.initialize_index

    def broken(*args, **kwargs):
        original(*args, **kwargs)
        raise ValueError("interrupted inventory")

    monkeypatch.setattr(mod, "initialize_index", broken)
    with pytest.raises(ValueError, match="interrupted inventory"):
        extract_jsonlines(request(source), out)
    with sqlite3.connect(out / "jsonlines.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM sources").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM streams").fetchone()[0] == 0
    monkeypatch.setattr(mod, "initialize_index", original)
    assert extract_jsonlines(request(source), out)["accepted"]


async def test_python_allocations_stay_bounded_by_batch(attachment_site, tmp_path):
    import tracemalloc

    peaks = []
    for count in (500, 5000):
        root = tmp_path / str(count)
        root.mkdir()
        data = b"".join((json.dumps({"id": i, "value": "x" * 200}) + "\n").encode() for i in range(count))
        source = await acquire(attachment_site, root, data, "data.jsonl")
        tracemalloc.start()
        try:
            result = extract_jsonlines(request(source, batch_lines=64), root / "out")
            peaks.append(tracemalloc.get_traced_memory()[1])
        finally:
            tracemalloc.stop()
        assert result["accepted"] and result["rows"] == count
    assert peaks[1] - peaks[0] < 3 * 1024**2 and max(peaks) < 16 * 1024**2, peaks
