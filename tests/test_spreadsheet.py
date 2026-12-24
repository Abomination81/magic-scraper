"""Actual acquired OOXML files, durable cell prefixes and explicit metadata."""

import json
import sqlite3
import pytest
from magic_scraper.spreadsheet import SpreadsheetRequest, extract_spreadsheets
from spreadsheet_fixture import package, rewrite
from test_file_batch import attachment_site as attachment_site
from browser_file_fixture import file_site as file_site
from test_delimited import acquire, rows


def request(source, **kw):
    return SpreadsheetRequest(source_dir=str(source), **kw)


async def test_shared_sparse_hidden_formulas_and_positional_values(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path, package(3, sparse=True), "data.xlsx")
    out = tmp_path / "out"
    result = extract_spreadsheets(request(source), out)
    assert result["accepted"] and result["cells"] == 13
    saved = rows(out / "records.jsonl")
    assert [r["record"]["value"] for r in saved[:6:2]] == [f"{i:08d} café" for i in range(3)]
    assert saved[4]["record"]["address"] == "A1000000"
    assert saved[1]["record"]["value"] == "0.00" and saved[1]["record"]["style"]["format_code"] == "00000"
    formula = saved[6]["record"]
    assert (
        formula["formula"]["text"] == "SUM(1,2)"
        and formula["raw_value_present"]
        and formula["raw_value"] == ""
    )
    assert saved[7]["record"]["formula"]["attributes"]["t"] == "shared"
    assert saved[8]["record"]["value"] == "" and saved[12]["record"]["value"] is None
    meta = rows(out / "metadata.jsonl")
    assert any(
        r["_source"]["kind"] == "sheet" and r["record"]["attributes"].get("state") == "veryHidden"
        for r in meta
    )
    assert any(r["_source"]["kind"] == "row" and r["record"]["attributes"]["hidden"] == "1" for r in meta)
    assert any(
        r["_source"]["kind"] == "part" and r["record"]["part"] == "xl/drawings/image.bin" for r in meta
    )
    assert len(rows(out / "associations.jsonl")) == 2
    before = (out / "records.jsonl").read_bytes()
    again = extract_spreadsheets(request(source), out)
    assert (
        again["accepted"]
        and again["items_added_this_run"] == 0
        and again["items_replayed_this_run"] == result["items"]
    )
    assert (out / "records.jsonl").read_bytes() == before


async def test_10003_rows_prefix_resume_and_complete_replay(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path, package(10003), "data.xlsx")
    out = tmp_path / "out"
    req = request(source, max_cells_per_run=226)
    first = extract_spreadsheets(req, out)
    assert not first["accepted"] and first["cells"] == 226 and first["reason"] == "cell_budget"
    prefix = (out / "records.jsonl").read_bytes()
    req.max_cells_per_run = 50000
    final = extract_spreadsheets(req, out)
    assert final["accepted"] and final["cells"] == 20013
    assert (out / "records.jsonl").read_bytes().startswith(prefix)
    saved = rows(out / "records.jsonl")
    assert [r["record"]["value"] for r in saved[:20006:2]] == [f"{i:08d} café" for i in range(10003)]
    assert [r["record"]["value"] for r in saved[1:20006:2]] == [f"{i}.00" for i in range(10003)]
    assert extract_spreadsheets(req, out)["items_added_this_run"] == 0


async def test_inline_strings_and_sheet_selection(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path, package(2, shared=False), "data.xlsx")
    out = tmp_path / "out"
    req = request(source, sheets=["Records"])
    result = extract_spreadsheets(req, out)
    assert result["accepted"] and result["cells"] == 4
    assert rows(out / "records.jsonl")[0]["record"]["value"] == "00000000 café"
    req.sheets = ["*"]
    with pytest.raises(ValueError, match="contract changed"):
        extract_spreadsheets(req, out)


@pytest.mark.parametrize(
    "change,reason",
    [
        (lambda b: b.replace(b"<v>0</v>", b"<v>99</v>", 1), "missing_shared_string"),
        (lambda b: b.replace(b's="1"', b's="99"', 1), "missing_cell_style"),
        (lambda b: b.replace(b'r="A1"', b'r="A2"', 1), "cell_row_coordinate_mismatch"),
        (
            lambda b: b.replace(b"<worksheet ", b'<!DOCTYPE worksheet [<!ENTITY e "hi">]><worksheet ', 1),
            "xml_dtd_or_entity_forbidden",
        ),
        (lambda b: b[:-20], "malformed_xml"),
    ],
)
async def test_invalid_inputs_preserve_checkpoints(attachment_site, tmp_path, change, reason):
    raw = rewrite(package(3), "xl/worksheets/custom.xml", change)
    source = await acquire(attachment_site, tmp_path, raw, "data.xlsx")
    out = tmp_path / "out"
    result = extract_spreadsheets(request(source, batch_items=4), out)
    assert not result["accepted"] and result["reason"] == reason
    before = (out / "records.jsonl").read_bytes()
    again = extract_spreadsheets(request(source, batch_items=4), out)
    assert not again["accepted"] and (out / "records.jsonl").read_bytes() == before


@pytest.mark.parametrize(
    "limits,reason",
    [
        ({"max_parts": 2}, "zip_part_count_budget"),
        ({"max_part_bytes": 100}, "zip_part_byte_budget"),
        ({"max_expanded_bytes": 200}, "zip_expanded_byte_budget"),
        ({"max_xml_bytes": 100}, "xml_byte_budget"),
        ({"max_xml_depth": 2}, "xml_depth_budget"),
        ({"max_items_per_run": 5}, "item_budget"),
        ({"max_output_bytes": 1}, "output_byte_budget"),
    ],
)
async def test_budgets_resume_without_losing_committed_items(attachment_site, tmp_path, limits, reason):
    source = await acquire(attachment_site, tmp_path, package(3), "data.xlsx")
    out = tmp_path / "out"
    result = extract_spreadsheets(request(source, **limits), out)
    assert not result["accepted"] and result["reason"] == reason
    prefix = (out / "items.jsonl").read_bytes()
    final = extract_spreadsheets(request(source), out)
    assert final["accepted"] and (out / "items.jsonl").read_bytes().startswith(prefix)


async def test_reconciliation_validates_cells_and_component_catalog(attachment_site, tmp_path):
    from magic_scraper.reconcile import ReconcileRequest, reconcile

    source = await acquire(attachment_site, tmp_path, package(5), "data.xlsx")
    out = tmp_path / "out"
    assert extract_spreadsheets(request(source), out)["accepted"]
    reference = tmp_path / "reference.jsonl"
    reference.write_text("".join(json.dumps(r["record"]) + "\n" for r in rows(out / "records.jsonl")))
    req = ReconcileRequest(
        reference={"path": str(reference)}, candidate={"path": str(out)}, require_complete_sources=False
    )
    result = reconcile(req, tmp_path / "comparison")
    assert result["accepted"], result
    with (out / "metadata.jsonl").open("ab") as f:
        f.write(b"{}\n")
    result = reconcile(req, tmp_path / "damaged")
    assert not result["accepted"] and "catalog" in result["reason"]


async def test_resealed_cell_value_is_checked_against_original(attachment_site, tmp_path):
    from magic_scraper.batch_spec import digest
    from magic_scraper.recipes import canonical
    from magic_scraper.spreadsheet_state import EMPTY

    source = await acquire(attachment_site, tmp_path, package(3), "data.xlsx")
    out = tmp_path / "out"
    req = request(source)
    assert extract_spreadsheets(req, out)["accepted"]
    with sqlite3.connect(out / "spreadsheet.sqlite3") as db:
        key, ordinal, raw = db.execute(
            "SELECT source,ordinal,body FROM items WHERE kind='cell' LIMIT 1"
        ).fetchone()
        value = json.loads(raw)
        value["record"]["value"] = "changed"
        raw = canonical(value)
        db.execute(
            "UPDATE items SET body=?,hash=?,bytes=? WHERE source=? AND ordinal=?",
            (raw, digest(raw), len(raw.encode()) + 1, key, ordinal),
        )
        chain = EMPTY
        for (hashed,) in db.execute("SELECT hash FROM items WHERE source=? ORDER BY ordinal", (key,)):
            chain = digest(chain + hashed)
        db.execute("UPDATE streams SET chain=? WHERE source=?", (chain, key))
    with pytest.raises(ValueError, match="committed prefix"):
        extract_spreadsheets(req, out)


async def test_source_payload_replacement_rejected(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path, package(2), "data.xlsx")
    out = tmp_path / "out"
    req = request(source)
    assert extract_spreadsheets(req, out)["accepted"]
    file = next((source / "files").glob("*.bin"))
    file.write_bytes(b"x" * file.stat().st_size)
    with pytest.raises(ValueError, match="SHA-256"):
        extract_spreadsheets(req, out)


@pytest.mark.parametrize(
    "mode,reason",
    [
        ("duplicate", "duplicate_or_ambiguous_package_part"),
        ("traversal", "unsafe_or_ambiguous_package_name"),
        ("symlink", "symlink_package_part"),
        ("central", "zip_directory_read_budget"),
    ],
)
async def test_archive_envelope_rejected(attachment_site, tmp_path, mode, reason):
    import io
    import zipfile
    import stat

    raw = io.BytesIO(package(1))
    with zipfile.ZipFile(raw, "a") as z:
        if mode == "duplicate":
            with pytest.warns(UserWarning):
                z.writestr("xl/book.xml", b"x")
        elif mode == "traversal":
            z.writestr("../outside", b"x")
        elif mode == "symlink":
            info = zipfile.ZipInfo("link")
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            z.writestr(info, b"/tmp/target")
        else:
            for i in range(2000):
                z.writestr(f"unknown/{i}", b"")
    source = await acquire(attachment_site, tmp_path, raw.getvalue(), "data.xlsx")
    result = extract_spreadsheets(request(source, max_central_directory_bytes=65558), tmp_path / "out")
    assert not result["accepted"] and result["reason"] == reason


async def test_large_xml_attribute_stops_and_can_resume(attachment_site, tmp_path):
    raw = rewrite(
        package(1),
        "xl/worksheets/custom.xml",
        lambda b: b.replace(b"<row ", b'<row custom="' + b"x" * 20000 + b'" ', 1),
    )
    source = await acquire(attachment_site, tmp_path, raw, "data.xlsx")
    out = tmp_path / "out"
    result = extract_spreadsheets(request(source, max_xml_token_bytes=4096), out)
    assert not result["accepted"] and result["reason"] == "xml_token_budget"
    assert extract_spreadsheets(request(source), out)["accepted"]


async def test_duplicate_cell_retains_committed_prefix(attachment_site, tmp_path):
    raw = rewrite(package(4), "xl/worksheets/custom.xml", lambda b: b.replace(b'<c r="B4"', b'<c r="A4"'))
    source = await acquire(attachment_site, tmp_path, raw, "data.xlsx")
    out = tmp_path / "out"
    req = request(source, batch_items=1)
    result = extract_spreadsheets(req, out)
    assert (
        not result["accepted"] and result["reason"] == "duplicate_cell_or_component" and result["cells"] == 7
    )
    before = (out / "records.jsonl").read_bytes()
    again = extract_spreadsheets(req, out)
    assert not again["accepted"] and (out / "records.jsonl").read_bytes() == before


def test_spreadsheet_policy_preserves_old_default_identity():
    from magic_scraper.acquisition_spec import AcquisitionRequest

    req = AcquisitionRequest(discovery={"url": "https://example.com"})
    assert "spreadsheet" not in req.model_dump()
    with pytest.raises(ValueError, match="requires download_files"):
        AcquisitionRequest(discovery={"url": "https://example.com"}, spreadsheet={}, download_files=False)


async def test_killed_process_resumes_committed_cell_prefix(attachment_site, tmp_path):
    import subprocess
    import sys

    source = await acquire(attachment_site, tmp_path, package(1000), "data.xlsx")
    out = tmp_path / "out"
    script = """import os,sys
from magic_scraper.spreadsheet import SpreadsheetRequest,SpreadsheetJob
from magic_scraper import spreadsheet
original=spreadsheet.workbook_items
def interrupted(*args):
 for n,row in enumerate(original(*args)):
  if n==1500:os._exit(17)
  yield row
spreadsheet.workbook_items=interrupted
SpreadsheetJob(SpreadsheetRequest(source_dir=sys.argv[1],batch_items=64),sys.argv[2]).run()
"""
    killed = subprocess.run([sys.executable, "-c", script, str(source), str(out)], capture_output=True)
    assert killed.returncode == 17
    with sqlite3.connect(out / "spreadsheet.sqlite3") as db:
        saved = db.execute("SELECT count(*) FROM items").fetchone()[0]
        cells = db.execute("SELECT count(*) FROM items WHERE kind='cell'").fetchone()[0]
    assert saved == 1472 and cells > 0
    final = extract_spreadsheets(request(source), out)
    assert final["accepted"] and final["cells"] == 2007 and final["items_replayed_this_run"] == saved


@pytest.mark.parametrize("path", ["/xlsx", "/popup-xlsx"])
async def test_automatic_browser_spreadsheet_acquisition(file_site, tmp_path, path):
    from pathlib import Path
    from magic_scraper.acquisition import acquire_site
    from magic_scraper.acquisition_spec import AcquisitionRequest
    from test_browser_files import request as browser_request, profile

    base, state = file_site
    state["require_cookie"] = True
    state["rows"] = 311
    profiles = tmp_path / "profiles"
    profile(base, profiles)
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
            spreadsheet=dict(max_cells_per_run=226),
            follow_record_links=False,
        )
    )
    out = tmp_path / "acquisition"
    first = await acquire_site(req, out)
    job = next(j for j in rows(out / "jobs.jsonl") if j["kind"] == "spreadsheet")
    assert not first["pipeline_exhausted"] and job["result"]["cells"] == 226
    prefix = Path(job["artifacts"]["dataset"]["path"]).read_bytes()
    req.spreadsheet.max_cells_per_run = 10000
    final = await acquire_site(req, out)
    assert final["pipeline_exhausted"], final
    job = next(j for j in rows(out / "jobs.jsonl") if j["kind"] == "spreadsheet")
    assert job["result"]["cells"] == 629
    assert Path(job["artifacts"]["dataset"]["path"]).read_bytes().startswith(prefix)
    refs = rows(out / "native-files.jsonl")
    assert len(refs) == 1 and refs[0]["browser_report"]
    assert state["denied"] == 0 and first["requests_this_run"] + final["requests_this_run"] == sum(
        state["hits"].values()
    )
    before = dict(state["hits"])
    again = await acquire_site(req, out)
    assert again["requests_this_run"] == again["stages_this_run"] == 0 and before == dict(state["hits"])


async def test_component_resolution_has_bounded_batch_memory(attachment_site, tmp_path):
    # Each individual string fits; the combination deliberately exceeds the lookup budget.
    raw = rewrite(package(4), "xl/strings.xml", lambda b: b.replace(b" caf\xc3\xa9", b" " + b"x" * 10000))
    source = await acquire(attachment_site, tmp_path, raw, "data.xlsx")
    out = tmp_path / "out"
    result = extract_spreadsheets(request(source, max_batch_bytes=25000), out)
    assert not result["accepted"] and result["reason"] == "component_batch_byte_budget"
    before = (out / "items.jsonl").read_bytes()
    final = extract_spreadsheets(request(source, batch_items=1, max_batch_bytes=25000), out)
    assert final["accepted"] and (out / "items.jsonl").read_bytes().startswith(before)


async def test_python_memory_growth_is_bounded_over_sparse_cells(attachment_site, tmp_path):
    import tracemalloc

    peaks = []
    for count in (1000, 10000):
        folder = tmp_path / str(count)
        folder.mkdir()
        source = await acquire(attachment_site, folder, package(count), "data.xlsx")
        tracemalloc.start()
        try:
            result = extract_spreadsheets(request(source), folder / "out")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert result["accepted"] and result["cells"] == count * 2 + 7
        peaks.append(peak)
    assert peaks[1] < peaks[0] + 4 * 1024**2 and peaks[1] < 32 * 1024**2, peaks


async def test_foreign_extension_cells_are_inventory_not_worksheet_values(attachment_site, tmp_path):
    raw = rewrite(
        package(1),
        "xl/worksheets/custom.xml",
        lambda b: b.replace(
            b"<sheetData>",
            b'<sheetData><x:row xmlns:x="urn:extension" r="3"><x:c r="A3"><x:v>extension</x:v></x:c></x:row>',
        ),
    )
    source = await acquire(attachment_site, tmp_path, raw, "data.xlsx")
    out = tmp_path / "out"
    result = extract_spreadsheets(request(source), out)
    assert result["accepted"] and result["cells"] == 9
    assert any(
        r["_source"]["kind"] == "worksheet_metadata" and r["record"]["xml"]["tag"] == "urn:extension}row"
        for r in rows(out / "metadata.jsonl")
    )


async def test_record_and_component_byte_limits_resume(attachment_site, tmp_path):
    raw = package(1)
    source = await acquire(attachment_site, tmp_path, raw, "data.xlsx")
    out = tmp_path / "out"
    partial = extract_spreadsheets(request(source, max_record_bytes=1024), out)
    assert not partial["accepted"] and partial["reason"] == "record_byte_budget"
    assert extract_spreadsheets(request(source), out)["accepted"]


async def test_read_only_zip64_and_archive_comment(attachment_site, tmp_path):
    import io
    import zipfile

    buffer = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(package(1))) as original,
        zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as target,
    ):
        target.comment = b"comment retained in original archive"
        for entry in original.infolist():
            with target.open(entry.filename, "w", force_zip64=True) as stream:
                stream.write(original.read(entry))
    source = await acquire(attachment_site, tmp_path, buffer.getvalue(), "data.xlsx")
    assert extract_spreadsheets(request(source), tmp_path / "out")["accepted"]


@pytest.mark.parametrize("path", ["/workbook.xlsx", "/workbook"])
async def test_automatic_direct_file_uses_url_name_or_observed_mime(file_site, tmp_path, path):
    from magic_scraper.acquisition import acquire_site
    from magic_scraper.acquisition_spec import AcquisitionRequest

    base, state = file_site
    state["rows"] = 5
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
            spreadsheet={},
            follow_record_links=False,
        )
    )
    out = tmp_path / "acquisition"
    result = await acquire_site(req, out)
    jobs = rows(out / "jobs.jsonl")
    extractor = next(j for j in jobs if j["kind"] == "spreadsheet")
    assert result["pipeline_exhausted"] and extractor["result"]["cells"] == 17
    before = dict(state["hits"])
    again = await acquire_site(req, out)
    assert again["requests_this_run"] == again["stages_this_run"] == 0 and before == dict(state["hits"])


@pytest.mark.parametrize("mode", ["encrypted", "compression"])
async def test_unsupported_zip_features_remain_explicit(attachment_site, tmp_path, mode):
    import io
    import struct
    import zipfile

    if mode == "encrypted":
        data = bytearray(package(1))
        local = data.find(b"PK\x03\x04")
        central = data.find(b"PK\x01\x02")
        for offset in (local + 6, central + 8):
            struct.pack_into("<H", data, offset, struct.unpack_from("<H", data, offset)[0] | 1)
        raw = bytes(data)
    else:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_BZIP2) as archive:
            archive.writestr("[Content_Types].xml", b"<Types/>")
        raw = buffer.getvalue()
    source = await acquire(attachment_site, tmp_path, raw, "data.xlsx")
    result = extract_spreadsheets(request(source), tmp_path / "out")
    assert not result["accepted"] and result["reason"] == "encrypted_or_unsupported_zip_part"
