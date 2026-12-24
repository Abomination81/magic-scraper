import io
import zipfile
import pytest
from magic_scraper.archives import ArchiveRequest, extract_archives
from magic_scraper.delimited import DelimitedRequest, extract_delimited
from magic_scraper.file_source import file_source
from test_delimited import acquire, rows
from test_file_batch import attachment_site as attachment_site
from browser_file_fixture import file_site as file_site


def bundle(entries, compression=zipfile.ZIP_DEFLATED):
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w", compression=compression) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return result.getvalue()


def request(source, **kw):
    return ArchiveRequest(source_dir=str(source), **kw)


@pytest.mark.parametrize("bad_source", [False, True])
async def test_archive_count_budget_advances_past_completed_and_terminal_sources(
    attachment_site, tmp_path, bad_source
):
    from magic_scraper.file_batch import download_batch
    from test_file_batch import manifest, options

    base, state = attachment_site
    for i in range(1, 4):
        state["data"][i] = b"not a zip" if bad_source and i == 1 else bundle([(f"{i}.txt", str(i).encode())])
    plan = manifest(
        tmp_path / "manifest.jsonl",
        [{"url": f"{base}/file/{i}", "name": f"{i}.zip"} for i in range(1, 4)],
    )
    source, out = tmp_path / "source", tmp_path / "archive"
    assert (await download_batch(plan, source, options()))["accepted"]
    req = request(source, max_archives_per_run=1)
    results = [extract_archives(req, out) for _ in range(4)]
    assert [r["archives_attempted_this_run"] for r in results] == [1, 1, 1, 0]
    assert results[-1]["states"]["complete"] == (2 if bad_source else 3)
    assert results[-1]["accepted"] is not bad_source
    assert results[-1]["members_replayed_this_run"] == (2 if bad_source else 3)


async def test_failed_member_attempts_obey_run_budget_and_do_not_starve_good_member(
    attachment_site, tmp_path
):
    import stat

    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as z:
        for name in ("bad1", "bad2"):
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            z.writestr(info, "target")
        z.writestr("good.txt", "kept")
    source = await acquire(attachment_site, tmp_path, raw.getvalue(), "data.zip")
    out, req = tmp_path / "archive", request(source, max_members_per_run=1)
    results = [extract_archives(req, out) for _ in range(3)]
    assert all(r["members_attempted_this_run"] == 1 for r in results)
    assert [r["states"].get("failed", 0) for r in results] == [1, 2, 2]
    assert results[-1]["states"]["complete"] == 1
    assert results[-1]["reason"] == "selected_members_unresolved"


async def test_source_input_bound_counts_ancestor_and_members_together(attachment_site, tmp_path):
    raw = bundle([("records.csv", b"1,2\n")])
    source = await acquire(attachment_site, tmp_path, raw, "data.zip")
    out = tmp_path / "archive"
    assert extract_archives(request(source), out)["accepted"]
    adapter = file_source(out, request(source, max_input_bytes=len(raw) + 3))
    try:
        adapter.open()
        with pytest.raises(ValueError, match="input bound"):
            list(adapter.files())
    finally:
        adapter.close()


async def test_zip64_comment_and_unicode_member_preserved(attachment_site, tmp_path):
    import hashlib

    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as z:
        z.comment = "archive é".encode()
        with z.open("données/é.csv", "w", force_zip64=True) as f:
            f.write(b"001,value\n")
    source = await acquire(attachment_site, tmp_path, raw.getvalue(), "data.zip")
    out = tmp_path / "archive"
    result = extract_archives(request(source), out)
    assert result["accepted"]
    member = rows(out / "members.jsonl")[0]
    assert member["entry"]["name"] == "données/é.csv"
    assert member["sha256"] == hashlib.sha256(b"001,value\n").hexdigest()
    assert extract_archives(request(source), out)["members_replayed_this_run"] == 1


@pytest.mark.parametrize("compression", [zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
async def test_corrupt_compressed_member_keeps_other_payloads(attachment_site, tmp_path, compression):
    raw = bytearray(bundle([("bad.txt", b"a" * 500), ("good.txt", b"kept")], compression))
    # Invalid compressed stream, while both the central directory and sibling remain readable.
    offset = 30 + len("bad.txt")
    raw[offset : offset + 4] = b"\xff\xff\xff\xff"
    source = await acquire(attachment_site, tmp_path, bytes(raw), "data.zip")
    out = tmp_path / "archive"
    result = extract_archives(request(source), out)
    assert not result["accepted"] and result["states"] == {"complete": 1, "failed": 1}
    assert rows(out / "files.jsonl")[0]["item"]["name"] == "good.txt"


async def test_zip_members_duplicate_payloads_lineage_and_csv(attachment_site, tmp_path):
    entries = [
        ("folder/a.csv", b"id,value\n001,alpha\n002,beta\n"),
        ("other/b.csv", b"id,value\n001,alpha\n002,beta\n"),
        ("empty.txt", b""),
        ("folder/", b""),
    ]
    source = await acquire(attachment_site, tmp_path, bundle(entries), "bundle.zip")
    out = tmp_path / "archive"
    result = extract_archives(request(source), out)
    assert (
        result["accepted"]
        and result["members"] == 4
        and result["selected_members"] == 3
        and result["unique_payloads"] == 2
    )
    assert len(rows(out / "source-associations.jsonl")) == 2
    refs = rows(out / "associations.jsonl")
    assert len(refs) == 3 and refs[0]["item"]["provenance"]["member_ordinal"] == 1
    from pathlib import Path

    assert all(Path(r["file"]).read_bytes() == dict(entries)[r["item"]["name"]] for r in refs)
    data = extract_delimited(
        DelimitedRequest(source_dir=str(out), include=["*.csv"], header="first_row", delimiter=","),
        tmp_path / "cells",
    )
    assert data["accepted"] and data["rows"] == 2
    assert [r["values"] for r in rows(tmp_path / "cells/records.jsonl")] == [
        ["001", "alpha"],
        ["002", "beta"],
    ]
    assert len(rows(tmp_path / "cells/associations.jsonl")) == 3
    again = extract_archives(request(source), out)
    assert (
        again["accepted"] and again["members_added_this_run"] == 0 and again["members_replayed_this_run"] == 3
    )


async def test_member_budget_preserves_prefix_and_resumes(attachment_site, tmp_path):
    entries = [(f"{i}.csv", f"{i},value\n".encode()) for i in range(35)]
    source = await acquire(attachment_site, tmp_path, bundle(entries), "many.zip")
    out = tmp_path / "archive"
    first = extract_archives(request(source, max_members_per_run=7), out)
    assert (
        not first["accepted"]
        and first["members_added_this_run"] == 7
        and first["reason"] == "archive_member_budget"
    )
    before = rows(out / "files.jsonl")
    with pytest.raises(ValueError, match="incomplete"):
        adapter = file_source(out, request(source))
        adapter.open()
    final = extract_archives(request(source), out)
    assert (
        final["accepted"]
        and final["members_added_this_run"] == 28
        and final["members_replayed_this_run"] == 7
    )
    after = {r["task"]: r for r in rows(out / "files.jsonl")}
    assert all(after[r["task"]] == r for r in before)


@pytest.mark.parametrize(
    "compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA]
)
async def test_standard_zip_compression_formats(attachment_site, tmp_path, compression):
    source = await acquire(
        attachment_site, tmp_path, bundle([("x.txt", b"text " * 1000)], compression), "data.zip"
    )
    result = extract_archives(request(source), tmp_path / "archive")
    assert result["accepted"] and result["members_added_this_run"] == 1


@pytest.mark.parametrize("name", ["../escape.csv", "/absolute.csv", "C:/drive.csv", "folder\\file.csv"])
async def test_unsafe_member_names_are_not_written(attachment_site, tmp_path, name):
    source = await acquire(attachment_site, tmp_path, bundle([(name, b"1,2\n")]), "bad.zip")
    out = tmp_path / "archive"
    result = extract_archives(request(source), out)
    assert not result["accepted"] and result["reason"] == "unsafe_member_name"
    assert not list((out / "payloads").iterdir()) and not list((out / "staging").iterdir())


async def test_duplicate_and_dot_aliases_are_rejected(attachment_site, tmp_path):
    source = await acquire(
        attachment_site, tmp_path, bundle([("x.csv", b"1,2\n"), ("./x.csv", b"3,4\n")]), "bad.zip"
    )
    result = extract_archives(request(source), tmp_path / "archive")
    assert not result["accepted"] and result["reason"] == "duplicate_or_ambiguous_member"


async def test_symlink_failure_preserves_other_members_and_can_be_excluded(attachment_site, tmp_path):
    import stat

    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as z:
        z.writestr("good.csv", b"1,2\n")
        entry = zipfile.ZipInfo("link")
        entry.create_system = 3
        entry.external_attr = (stat.S_IFLNK | 0o777) << 16
        z.writestr(entry, "../target")
    source = await acquire(attachment_site, tmp_path, output.getvalue(), "data.zip")
    out = tmp_path / "archive"
    first = extract_archives(request(source), out)
    assert (
        not first["accepted"]
        and first["states"] == {"complete": 1, "failed": 1}
        and first["reason"] == "selected_members_unresolved"
    )
    assert rows(out / "members.jsonl")[1]["reason"] == "symlink_member"
    again = extract_archives(request(source), out)
    assert again["members_added_this_run"] == 0
    selected = extract_archives(request(source, exclude_members=["link"]), tmp_path / "selected")
    assert selected["accepted"] and selected["states"] == {"complete": 1, "skipped": 1}


@pytest.mark.parametrize(
    "options,reason",
    [
        ({"max_member_bytes": 100}, "archive_member_byte_budget"),
        ({"max_expanded_bytes_per_run": 100}, "archive_run_byte_budget"),
        ({"max_output_bytes": 100}, "archive_output_byte_budget"),
        ({"max_compression_ratio": 1}, "archive_compression_ratio_budget"),
        ({"max_expanded_bytes": 100}, "archive_declared_byte_budget"),
        ({"max_members": 1}, "archive_member_count_budget"),
        ({"max_total_members": 1}, "archive_total_member_budget"),
        ({"max_inventory_bytes": 1024}, "archive_inventory_byte_budget"),
    ],
)
async def test_archive_resource_stops_resume_after_raising_limits(attachment_site, tmp_path, options, reason):
    source = await acquire(
        attachment_site,
        tmp_path,
        bundle(
            [("first-" + "x" * 200 + ".csv", b"1,2\n"), ("second-" + "x" * 200 + ".csv", b"a,b\n" * 2000)]
        ),
        "data.zip",
    )
    out = tmp_path / "archive"
    first = extract_archives(request(source, **options), out)
    assert not first["accepted"] and first["reason"] == reason
    before = rows(out / "files.jsonl")
    final = extract_archives(request(source), out)
    assert final["accepted"] and final["states"] == {"complete": 2}
    after = {r["task"]: r for r in rows(out / "files.jsonl")}
    assert all(after[r["task"]] == r for r in before)
    assert not list((out / "staging").iterdir())


async def test_central_directory_read_is_bounded_before_entry_inventory(attachment_site, tmp_path):
    data = bundle([(f"{i:06d}-" + ("name" * 40) + ".csv", b"1,2\n") for i in range(500)])
    source = await acquire(attachment_site, tmp_path, data, "data.zip")
    out = tmp_path / "archive"
    first = extract_archives(request(source, max_central_directory_bytes=65558), out)
    assert not first["accepted"] and first["reason"] == "zip_directory_read_budget"
    assert extract_archives(request(source), out)["accepted"]


async def test_duplicate_content_succeeds_at_unique_payload_disk_budget(attachment_site, tmp_path):
    raw = b"x,y\n" * 1000
    source = await acquire(attachment_site, tmp_path, bundle([("a.csv", raw), ("b.csv", raw)]), "data.zip")
    result = extract_archives(request(source, max_output_bytes=len(raw)), tmp_path / "archive")
    assert (
        result["accepted"] and result["unique_payloads"] == 1 and result["payload_storage_bytes"] == len(raw)
    )


@pytest.mark.parametrize("mode", ["encrypted", "compression", "crc"])
async def test_unsupported_or_corrupt_members_are_explicit(attachment_site, tmp_path, mode):
    import struct

    raw = bytearray(bundle([("x.csv", b"1,2\n")]))
    local = raw.index(b"PK\x03\x04")
    central = raw.index(b"PK\x01\x02")
    if mode == "encrypted":
        struct.pack_into("<H", raw, local + 6, 1)
        struct.pack_into("<H", raw, central + 8, 1)
    elif mode == "compression":
        struct.pack_into("<H", raw, local + 8, 99)
        struct.pack_into("<H", raw, central + 10, 99)
    else:
        struct.pack_into("<I", raw, central + 16, 123)
    source = await acquire(attachment_site, tmp_path, bytes(raw), "data.zip")
    out = tmp_path / "archive"
    result = extract_archives(request(source), out)
    assert not result["accepted"] and result["states"] == {"failed": 1} and result["unique_payloads"] == 0
    expected = {
        "encrypted": "encrypted_member",
        "compression": "unsupported_member_compression",
        "crc": "invalid_or_unsupported_zip_member",
    }[mode]
    assert rows(out / "members.jsonl")[0]["reason"] == expected


async def test_changed_selection_and_original_source_rejected(attachment_site, tmp_path):
    from pathlib import Path

    source = await acquire(attachment_site, tmp_path, bundle([("x.csv", b"1,2\n")]), "data.zip")
    out = tmp_path / "archive"
    assert extract_archives(request(source), out)["accepted"]
    with pytest.raises(ValueError, match="contract changed"):
        extract_archives(request(source, members=["x.csv"]), out)
    item = rows(source / "files.jsonl")[0]
    path = Path(item["file"])
    raw = path.read_bytes()
    path.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    with pytest.raises(ValueError, match="SHA-256|hash"):
        extract_archives(request(source), out)


async def test_resealed_member_payload_still_checked_against_original(attachment_site, tmp_path):
    import hashlib
    import sqlite3
    from magic_scraper.archive_state import seal, row_value

    source = await acquire(attachment_site, tmp_path, bundle([("x.csv", b"1,2\n")]), "data.zip")
    out = tmp_path / "archive"
    assert extract_archives(request(source), out)["accepted"]
    wrong = b"9,8\n"
    hashed = hashlib.sha256(wrong).hexdigest()
    (out / "payloads" / (hashed + ".bin")).write_bytes(wrong)
    with sqlite3.connect(out / "archive.sqlite3") as db:
        row = db.execute("SELECT id,source,ordinal,body,status,sha,bytes,reason FROM members").fetchone()
        value = row_value(row)
        value["sha256"] = hashed
        db.execute("UPDATE members SET sha=?,seal=? WHERE id=?", (hashed, seal(value), value["id"]))
    with pytest.raises(ValueError, match="differs from original"):
        extract_archives(request(source), out)


async def test_downstream_verifies_payload_and_parent_catalogs(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path, bundle([("x.csv", b"1,2\n")]), "data.zip")
    out = tmp_path / "archive"
    assert extract_archives(request(source), out)["accepted"]
    path = out / "source-associations.jsonl"
    original = path.read_bytes()
    path.write_bytes(original + b"{}\n")
    adapter = file_source(out, request(source))
    try:
        with pytest.raises(ValueError, match="receipt mismatch"):
            adapter.open()
    finally:
        adapter.close()


async def test_streaming_payload_memory_does_not_scale_with_file_size(attachment_site, tmp_path):
    import tracemalloc

    peaks = []
    for size in (1024**2, 16 * 1024**2):
        folder = tmp_path / str(size)
        folder.mkdir()
        source = await acquire(attachment_site, folder, bundle([("data.bin", b"x" * size)]), "data.zip")
        tracemalloc.start()
        try:
            result = extract_archives(request(source, max_compression_ratio=100000), folder / "archive")
            peaks.append(tracemalloc.get_traced_memory()[1])
        finally:
            tracemalloc.stop()
        assert result["accepted"] and result["payload_storage_bytes"] == size
    assert peaks[1] < peaks[0] + 4 * 1024**2 and peaks[1] < 16 * 1024**2, peaks


async def test_process_death_preserves_committed_members_and_cleans_staging(attachment_site, tmp_path):
    import subprocess
    import sys
    import sqlite3

    source = await acquire(
        attachment_site,
        tmp_path,
        bundle([(f"{i}.csv", f"{i},value\n".encode()) for i in range(20)]),
        "data.zip",
    )
    out = tmp_path / "archive"
    script = """import os,sys
from magic_scraper.archives import ArchiveRequest,ArchiveJob
original=ArchiveJob.extract_member
def interrupted(self,*args):
 original(self,*args)
 if self.added==7:os._exit(17)
ArchiveJob.extract_member=interrupted
ArchiveJob(ArchiveRequest(source_dir=sys.argv[1]),sys.argv[2]).run()
"""
    killed = subprocess.run([sys.executable, "-c", script, str(source), str(out)], capture_output=True)
    assert killed.returncode == 17
    with sqlite3.connect(out / "archive.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM members WHERE status='complete'").fetchone()[0] == 7
    (out / "staging" / ("a" * 64 + ".part")).write_bytes(b"interrupted temporary payload")
    result = extract_archives(request(source), out)
    assert (
        result["accepted"]
        and result["members_added_this_run"] == 13
        and result["members_replayed_this_run"] == 7
    )
    assert not list((out / "staging").iterdir())


@pytest.mark.parametrize("path", ["/bundle.zip", "/bundle", "/popup-zip"])
async def test_automatic_mixed_archive_handoffs_and_nested_scope(file_site, tmp_path, path):
    from pathlib import Path
    from magic_scraper.acquisition import acquire_site
    from magic_scraper.acquisition_spec import AcquisitionRequest
    from test_browser_files import request as browser_request, profile

    base, state = file_site
    state["rows"] = 41
    discovery = dict(
        url=base + path,
        allow_private=True,
        respect_robots=False,
        delay=0,
        max_depth=0,
        conventional_documents=False,
        recover_links=False,
    )
    browser = []
    if path == "/popup-zip":
        state["require_cookie"] = True
        profiles = tmp_path / "profiles"
        profile(base, profiles)
        discovery.update(access_profile="file-fixture", profiles_dir=str(profiles))
        browser = [browser_request(base + path).model_dump(exclude_unset=True)]
    req = AcquisitionRequest.model_validate(
        dict(
            discovery=discovery,
            browser_jobs=browser,
            archive=dict(max_members_per_run=2, nested_depth=2),
            spreadsheet={},
            delimited=dict(header="first_row", delimiter=","),
            documents=dict(tables="off", ocr="never"),
            follow_record_links=False,
            max_seconds=180,
        )
    )
    out = tmp_path / "workflow"
    first = await acquire_site(req, out)
    assert not first["pipeline_exhausted"]
    jobs = rows(out / "jobs.jsonl")
    parent = next(j for j in jobs if j["kind"] == "archive")
    assert parent["result"]["members_added_this_run"] == 2
    stable = rows(Path(parent["artifacts"]["files"]["path"]))
    req.archive.max_members_per_run = 1000
    final = await acquire_site(req, out)
    assert final["pipeline_exhausted"], final
    jobs = rows(out / "jobs.jsonl")
    archives = [j for j in jobs if j["kind"] == "archive"]
    assert len(archives) == 2
    assert sorted(j["result"]["selected_members"] for j in archives) == [1, 7]
    csv = [j for j in jobs if j["kind"] == "delimited"]
    assert sorted(j["result"]["rows"] for j in csv) == [2, 41]
    assert next(j for j in jobs if j["kind"] == "spreadsheet")["result"]["cells"] == 89
    assert next(j for j in jobs if j["kind"] == "parquet")["result"]["rows"] == 41
    assert next(j for j in jobs if j["kind"] == "pdf")["result"]["accepted"]
    assert len(rows(out / "native-files.jsonl")) >= 8
    assert all(Path(r["file"]).is_file() for r in stable)
    before = dict(state["hits"])
    again = await acquire_site(AcquisitionRequest.model_validate(req.runnable_spec()), out)
    assert (
        again["pipeline_exhausted"]
        and again["requests_this_run"] == again["stages_this_run"] == 0
        and before == dict(state["hits"])
    )
    assert state["denied"] == 0


async def test_nested_archives_stop_at_explicit_boundary(file_site, tmp_path):
    from magic_scraper.acquisition import acquire_site
    from magic_scraper.acquisition_spec import AcquisitionRequest

    base, state = file_site
    state["rows"] = 2
    req = AcquisitionRequest.model_validate(
        dict(
            discovery=dict(
                url=base + "/bundle.zip",
                allow_private=True,
                respect_robots=False,
                max_depth=0,
                conventional_documents=False,
                recover_links=False,
            ),
            archive={},
            follow_record_links=False,
            extract_pdf=False,
            extract_parquet=False,
        )
    )
    out = tmp_path / "workflow"
    result = await acquire_site(req, out)
    assert result["pipeline_exhausted"]
    assert len([j for j in rows(out / "jobs.jsonl") if j["kind"] == "archive"]) == 1
    assert any(
        r["reason"] == "archive_nesting_boundary_original_member_preserved"
        for r in rows(out / "issues.jsonl")
    )
    req.archive.nested_depth = 2
    with pytest.raises(ValueError, match="scope"):
        await acquire_site(req, out)


async def test_archive_pdf_and_spreadsheet_links_discover_api_without_schema_urls(file_site, tmp_path):
    from archive_fixture import mixed_archive
    from magic_scraper.acquisition import acquire_site
    from magic_scraper.acquisition_spec import AcquisitionRequest

    base, state = file_site
    state["archive_payload"] = mixed_archive(3, link=base + "/archive-api")
    req = AcquisitionRequest.model_validate(
        dict(
            discovery=dict(
                url=base + "/bundle.zip",
                allow_private=True,
                respect_robots=False,
                max_depth=0,
                conventional_documents=False,
                recover_links=False,
            ),
            archive={},
            spreadsheet={},
            documents=dict(tables="off", ocr="never"),
        )
    )
    out = tmp_path / "workflow"
    result = await acquire_site(req, out)
    assert result["pipeline_exhausted"], result
    jobs = rows(out / "jobs.jsonl")
    api = next(j for j in jobs if j["kind"] == "api")
    assert api["result"]["records"] == 3
    assert state["hits"]["/archive-api"] == 2  # Discovery and extraction.
    assert "schemas.openxmlformats.org" not in str([j["spec"] for j in jobs])
    assert len([j for j in jobs if j["kind"] == "api"]) == 1
