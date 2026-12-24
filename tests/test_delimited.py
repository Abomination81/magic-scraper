"""Actual acquired delimited files, faithful values, durable prefixes and validation."""

import csv
import hashlib
import io
import json
import sqlite3

import pytest

from magic_scraper.delimited import DelimitedRequest, extract_delimited
from magic_scraper.file_batch import download_batch
from test_file_batch import attachment_site as attachment_site
from test_file_batch import manifest, options, rows
from browser_file_fixture import file_site as file_site


async def acquire(site, path, data, name="records.csv"):
    base, state = site
    state["data"][1] = data
    plan = manifest(
        path / "manifest.jsonl",
        [
            {
                "url": base + "/file/1",
                "name": name,
                "expected_sha256": hashlib.sha256(data).hexdigest(),
                "provenance": {"parent": n},
            }
            for n in (1, 2)
        ],
    )
    out = path / "source"
    assert (await download_batch(plan, out, options(allow_html=data.startswith(b"<!doctype html"))))[
        "accepted"
    ]
    return out


def data(count=10003):
    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerow(["id", "value"])
    for i in range(count):
        writer.writerow([str(i).zfill(8), f"row é {i}"])
    return buf.getvalue().encode()


def request(source, **kw):
    return DelimitedRequest(source_dir=str(source), **kw)


async def test_exact_string_rows_resumable_prefix_and_reuse(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path, data())
    out = tmp_path / "extracted"
    req = request(source, header="first_row", max_rows_per_run=226)
    first = extract_delimited(req, out)
    assert not first["accepted"] and first["rows"] == 226 and first["reason"] == "row_budget"
    prefix = (out / "records.jsonl").read_bytes()
    req.max_rows_per_run = 20000
    final = extract_delimited(req, out)
    assert final["accepted"] and final["rows"] == 10003 and final["rows_replayed_this_run"] == 226
    assert (out / "records.jsonl").read_bytes().startswith(prefix)
    saved = rows(out / "records.jsonl")
    assert [r["values"] for r in saved] == [[str(i).zfill(8), f"row é {i}"] for i in range(10003)]
    assert saved[0]["record"] == {"column_1": "00000000", "column_2": "row é 0"}
    assert saved[-1]["_source"]["row_in_file"] == 10004
    assert len(rows(out / "associations.jsonl")) == 2
    before = (out / "records.jsonl").read_bytes()
    again = extract_delimited(req, out)
    assert (
        again["accepted"] and again["rows_added_this_run"] == 0 and again["rows_replayed_this_run"] == 10003
    )
    assert (out / "records.jsonl").read_bytes() == before


@pytest.mark.parametrize(
    "delimiter,encoding", [("\t", "utf-8-sig"), (";", "utf-16"), ("|", "utf-32"), (",", "cp1252")]
)
async def test_bom_encoding_and_dialect_preserve_values(attachment_site, tmp_path, delimiter, encoding):
    raw = delimiter.join(["id", "label"]) + "\r\n" + delimiter.join(["0007", "café"]) + "\r\n"
    source = await acquire(attachment_site, tmp_path, raw.encode(encoding))
    req = request(source, encoding="cp1252" if encoding == "cp1252" else "auto", header="first_row")
    result = extract_delimited(req, tmp_path / "out")
    assert result["accepted"]
    assert rows(tmp_path / "out/records.jsonl")[0]["values"] == ["0007", "café"]


async def test_duplicate_blank_headers_multiline_empty_and_ragged_records(attachment_site, tmp_path):
    raw = 'id,id,,value\r\n0007,9007199254740993,"café\nline two",=1+1\r\n\r\n8,9,tail,\r\nshort\r\n1,2,3,4,extra\r\n'
    source = await acquire(attachment_site, tmp_path, raw.encode())
    out = tmp_path / "out"
    result = extract_delimited(request(source, delimiter=",", header="first_row"), out)
    assert result["accepted"] and result["rows"] == 5
    table = rows(out / "tables.jsonl")[0]
    assert table["header"]["values"] == ["id", "id", "", "value"]
    records = rows(out / "records.jsonl")
    assert [r["values"] for r in records] == [
        ["0007", "9007199254740993", "café\nline two", "=1+1"],
        [],
        ["8", "9", "tail", ""],
        ["short"],
        ["1", "2", "3", "4", "extra"],
    ]
    assert [(r["_source"]["line_start"], r["_source"]["line_end"]) for r in records] == [
        (2, 3),
        (4, 4),
        (5, 5),
        (6, 6),
        (7, 7),
    ]
    assert extract_delimited(request(source, delimiter=",", header="first_row"), out)["accepted"]


@pytest.mark.parametrize(
    "raw", [b"a,b;c\n1,2;3\n", b"single\ncolumn\n", b"<!doctype html><html>challenge</html>"]
)
async def test_ambiguous_text_is_not_silently_accepted(attachment_site, tmp_path, raw):
    source = await acquire(attachment_site, tmp_path, raw)
    out = tmp_path / "out"
    result = extract_delimited(request(source), out)
    assert not result["accepted"] and result["rows"] == 0 and result["unresolved_files"] == 1
    with pytest.raises(ValueError, match="parser contract"):
        extract_delimited(request(source, delimiter=","), out)


@pytest.mark.parametrize(
    "raw,reason",
    [
        (b'one,two\n1,"unfinished\n', "malformed_delimited_record"),
        (b"a,b\n1,\xff\n", "invalid_text_encoding"),
        (b"a,b\n1,\x00\n", "nul_in_text"),
    ],
)
async def test_malformed_or_invalid_sources_remain_partial(attachment_site, tmp_path, raw, reason):
    source = await acquire(attachment_site, tmp_path, raw)
    result = extract_delimited(request(source, delimiter=","), tmp_path / "out")
    assert not result["accepted"] and result["reason"] == reason


@pytest.mark.parametrize(
    "option,small",
    [
        ("max_field_chars", 3),
        ("max_record_chars", 10),
        ("max_columns", 1),
        ("max_record_bytes", 160),
        ("max_output_bytes", 200),
        ("max_batch_bytes", 160),
    ],
)
async def test_parser_and_output_budgets_can_resume(attachment_site, tmp_path, option, small):
    source = await acquire(attachment_site, tmp_path, data(8))
    req = request(source, delimiter=",", header="first_row", **{option: small})
    before = csv.field_size_limit()
    first = extract_delimited(req, tmp_path / "out")
    assert not first["accepted"] and "budget" in first["reason"]
    assert csv.field_size_limit() == before
    setattr(req, option, getattr(request(source), option))
    final = extract_delimited(req, tmp_path / "out")
    assert final["accepted"] and final["rows"] == 8


async def test_resealed_wrong_values_rejected_against_complete_source(attachment_site, tmp_path):
    from magic_scraper.batch_spec import digest
    from magic_scraper.recipes import canonical

    source = await acquire(attachment_site, tmp_path, data(2))
    out = tmp_path / "out"
    req = request(source, header="first_row")
    assert extract_delimited(req, out)["accepted"]
    with sqlite3.connect(out / "delimited.sqlite3") as db:
        key, raw = db.execute("SELECT source,body FROM records WHERE ordinal=1").fetchone()
        value = json.loads(raw)
        value["values"][0] = value["record"]["column_1"] = "altered"
        raw = canonical(value)
        db.execute(
            "UPDATE records SET body=?,hash=?,bytes=? WHERE ordinal=1",
            (raw, digest(raw), len(raw.encode()) + 1),
        )
        chain = hashlib.sha256(b"").hexdigest()
        for (hashed,) in db.execute("SELECT hash FROM records ORDER BY ordinal"):
            chain = digest(chain + hashed)
        db.execute("UPDATE streams SET chain=? WHERE source=?", (chain, key))
    with pytest.raises(ValueError, match="committed prefix"):
        extract_delimited(req, out)


async def test_payload_corruption_rejected(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path, data(2))
    req = request(source)
    assert extract_delimited(req, tmp_path / "out")["accepted"]
    file = next((source / "files").glob("*.bin"))
    file.write_bytes(b"x" * file.stat().st_size)
    with pytest.raises(ValueError, match="SHA-256"):
        extract_delimited(req, tmp_path / "out")


async def test_reconciliation_uses_verified_delimited_checkpoint(attachment_site, tmp_path):
    from magic_scraper.reconcile import ReconcileRequest, reconcile

    source = await acquire(attachment_site, tmp_path, data(311))
    out = tmp_path / "out"
    req = request(source, header="first_row")
    assert extract_delimited(req, out)["accepted"]
    reference = tmp_path / "reference.jsonl"
    reference.write_text(
        "".join(
            json.dumps({"column_1": str(i).zfill(8), "column_2": f"row é {i}"}) + "\n" for i in range(311)
        )
    )
    result = reconcile(
        ReconcileRequest(
            reference={"path": str(reference)},
            candidate={"path": str(out)},
            identity_paths=["/column_1"],
            require_complete_sources=False,
        ),
        tmp_path / "comparison",
    )
    assert result["accepted"], result
    with sqlite3.connect(out / "delimited.sqlite3") as db:
        db.execute("UPDATE records SET body='{}' WHERE ordinal=1")
    damaged = reconcile(
        ReconcileRequest(reference={"path": str(reference)}, candidate={"path": str(out)}),
        tmp_path / "changed-comparison",
    )
    assert not damaged["accepted"] and "Delimited record" in damaged["reason"]


async def test_process_exit_preserves_committed_prefix(attachment_site, tmp_path):
    import subprocess
    import sys

    source = await acquire(attachment_site, tmp_path, data())
    out = tmp_path / "out"
    code = """import os,sys
from contextlib import contextmanager
import magic_scraper.delimited as mod
original=mod.read_rows
@contextmanager
def interrupted(*a,**kw):
    with original(*a,**kw) as stream:
        def emit():
            for i,row in enumerate(stream):
                if i==450:os._exit(17)
                yield row
        yield emit()
mod.read_rows=interrupted
mod.extract_delimited(mod.DelimitedRequest(source_dir=sys.argv[1],header='first_row',delimiter=',',batch_rows=64),sys.argv[2])
"""
    process = subprocess.run(
        [sys.executable, "-c", code, str(source), str(out)], capture_output=True, timeout=30
    )
    assert process.returncode == 17, process.stderr.decode()
    with sqlite3.connect(out / "delimited.sqlite3") as db:
        committed = db.execute("SELECT body FROM records ORDER BY ordinal").fetchall()
    assert len(committed) == 448
    final = extract_delimited(request(source, header="first_row", delimiter=","), out)
    assert final["accepted"] and final["rows"] == 10003
    assert [json.loads(body) for (body,) in committed] == rows(out / "records.jsonl")[:448]


def test_optional_acquisition_contract_preserves_old_identity():
    from magic_scraper.acquisition_spec import AcquisitionRequest

    assert "delimited" not in AcquisitionRequest(discovery={"url": "https://publisher.test"}).model_dump()
    with pytest.raises(ValueError, match="requires download_files"):
        AcquisitionRequest(discovery={"url": "https://publisher.test"}, download_files=False, delimited={})


@pytest.mark.parametrize("path", ["/blob", "/http", "/popup-csv"])
async def test_automatic_browser_delimited_acquisition(file_site, tmp_path, path):
    from magic_scraper.acquisition import acquire_site
    from magic_scraper.acquisition_spec import AcquisitionRequest
    from test_browser_files import request as browser_request, profile

    base, state = file_site
    profiles = tmp_path / "profiles"
    profile(base, profiles)
    state["require_cookie"] = True
    req = AcquisitionRequest.model_validate(
        dict(
            discovery=dict(
                url=base + path,
                allow_private=True,
                respect_robots=False,
                delay=0,
                max_depth=0,
                conventional_documents=False,
                access_profile="file-fixture",
                profiles_dir=str(profiles),
            ),
            browser_jobs=[browser_request(base + path).model_dump(exclude_unset=True)],
            delimited=dict(header="first_row", max_rows_per_run=226),
            follow_record_links=False,
        )
    )
    out = tmp_path / "acquisition"
    first = await acquire_site(req, out)
    assert not first["pipeline_exhausted"], first
    job = next(j for j in rows(out / "jobs.jsonl") if j["kind"] == "delimited")
    assert job["result"]["rows"] == 226
    dataset = job["artifacts"]["dataset"]["path"]
    from pathlib import Path

    prefix = Path(dataset).read_bytes()
    req.delimited.max_rows_per_run = 20000
    final = await acquire_site(req, out)
    assert final["pipeline_exhausted"], final
    job = next(j for j in rows(out / "jobs.jsonl") if j["kind"] == "delimited")
    current = Path(job["artifacts"]["dataset"]["path"])
    assert current.read_bytes().startswith(prefix)
    assert [r["values"] for r in rows(current)] == [[str(i), f"row {i}"] for i in range(10003)]
    refs = rows(out / "native-files.jsonl")
    assert len(refs) == 1 and refs[0]["browser_report"]
    assert state["denied"] == 0 and first["requests_this_run"] + final["requests_this_run"] == sum(
        state["hits"].values()
    )
    before = dict(state["hits"])
    again = await acquire_site(req, out)
    assert again["requests_this_run"] == again["stages_this_run"] == 0 and before == dict(state["hits"])


@pytest.mark.parametrize(
    "quote,escape,raw,wanted",
    [
        ("'", None, "a;b\n'one;two';'it''s'\n", ["one;two", "it's"]),
        ('"', "\\", "a;b\none\\;two;three\n", ["one;two", "three"]),
    ],
)
async def test_explicit_quote_and_escape_contract(attachment_site, tmp_path, quote, escape, raw, wanted):
    source = await acquire(attachment_site, tmp_path, raw.encode())
    req = request(source, delimiter=";", quotechar=quote, escapechar=escape, header="first_row")
    assert extract_delimited(req, tmp_path / "out")["accepted"]
    assert rows(tmp_path / "out/records.jsonl")[0]["values"] == wanted
    assert extract_delimited(req, tmp_path / "out")["accepted"]


async def test_header_metadata_budget_resumes(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path, ("long" * 3000 + ",second\nx,y\n").encode())
    req = request(source, delimiter=",", header="first_row", max_metadata_bytes=4096)
    partial = extract_delimited(req, tmp_path / "out")
    assert partial["reason"] == "header_metadata_budget" and partial["rows"] == 0
    req.max_metadata_bytes = 20000
    assert extract_delimited(req, tmp_path / "out")["accepted"]


async def test_explicit_empty_file_and_header_requirement(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path, b"")
    complete = extract_delimited(request(source, delimiter=","), tmp_path / "empty")
    assert complete["accepted"] and complete["rows"] == 0
    partial = extract_delimited(request(source, delimiter=",", header="first_row"), tmp_path / "header")
    assert not partial["accepted"] and partial["reason"] == "requested_header_missing"


async def test_resealed_format_and_header_provenance_rejected(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path, data(3))
    out = tmp_path / "out"
    req = request(source, delimiter=",", header="first_row")
    assert extract_delimited(req, out)["accepted"]
    with sqlite3.connect(out / "delimited.sqlite3") as db:
        original = db.execute("SELECT format FROM streams").fetchone()[0]
        db.execute("UPDATE streams SET format=?", (json.dumps({"encoding": "utf-8", "delimiter": ";"}),))
    with pytest.raises(ValueError, match="delimiter differs"):
        extract_delimited(req, out)
    with sqlite3.connect(out / "delimited.sqlite3") as db:
        db.execute("UPDATE streams SET format=?", (original,))
        db.execute(
            "UPDATE streams SET header=?",
            (json.dumps({"values": ["changed", "names"], "line_start": 1, "line_end": 1}),),
        )
    with pytest.raises(ValueError, match="header changed"):
        extract_delimited(req, out)


async def test_python_memory_does_not_grow_with_all_csv_rows(attachment_site, tmp_path):
    import tracemalloc

    peaks = []
    for count in (5000, 50000):
        folder = tmp_path / str(count)
        folder.mkdir()
        source = await acquire(attachment_site, folder, data(count))
        tracemalloc.start()
        try:
            result = extract_delimited(request(source, delimiter=",", header="first_row"), folder / "out")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert result["accepted"] and result["rows"] == count
        peaks.append(peak)
    assert peaks[1] < peaks[0] + 4 * 1024**2 and peaks[1] < 16 * 1024**2, peaks


@pytest.mark.parametrize("column", ["format", "header"])
async def test_padded_checkpoint_metadata_rejected(attachment_site, tmp_path, column):
    source = await acquire(attachment_site, tmp_path, data(2))
    out = tmp_path / "out"
    req = request(source, delimiter=",", header="first_row", max_metadata_bytes=4096)
    assert extract_delimited(req, out)["accepted"]
    # Column is a fixed parameterized fixture choice, never caller input.
    with sqlite3.connect(out / "delimited.sqlite3") as db:
        value = db.execute(f"SELECT {column} FROM streams").fetchone()[0]
        db.execute(f"UPDATE streams SET {column}=?", (value + " " * 5000,))
    with pytest.raises(ValueError, match="metadata exceeds bound"):
        extract_delimited(req, out)


async def test_one_malformed_file_preserves_other_complete_file(attachment_site, tmp_path):
    base, state = attachment_site
    state["data"][1], state["data"][2] = b'a,b\nvalid,prefix\n"unterminated', data(20)
    plan = manifest(
        tmp_path / "manifest.jsonl", [{"url": base + f"/file/{i}", "name": f"table-{i}.csv"} for i in (1, 2)]
    )
    source = tmp_path / "source"
    assert (await download_batch(plan, source, options()))["accepted"]
    out = tmp_path / "out"
    req = request(source, delimiter=",", header="first_row")
    result = extract_delimited(req, out)
    assert not result["accepted"] and result["rows"] == 21
    assert result["completed_files"] == result["unresolved_files"] == 1
    before = (out / "records.jsonl").read_bytes()
    again = extract_delimited(req, out)
    assert not again["accepted"] and again["rows_added_this_run"] == 0
    assert (out / "records.jsonl").read_bytes() == before
