import gzip
import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest

from magic_scraper.archives import ArchiveRequest, extract_archives
from magic_scraper.tar_spec import TarOptions
from magic_scraper.jsonl import JSONLinesRequest, extract_jsonlines
from test_delimited import acquire
from test_file_batch import attachment_site as attachment_site
from browser_file_fixture import file_site as file_site


def rows(path):
    return [json.loads(line) for line in Path(path).read_bytes().split(b"\n") if line]


def bundle(entries, format=tarfile.PAX_FORMAT, pax_headers=None):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w", format=format, pax_headers=pax_headers) as archive:
        for name, raw in entries:
            info = name if isinstance(name, tarfile.TarInfo) else tarfile.TarInfo(name)
            info.size = len(raw)
            archive.addfile(info, io.BytesIO(raw))
    return data.getvalue()


def request(source, **kw):
    return ArchiveRequest(source_dir=str(source), tar=TarOptions(), **kw)


def pax(**fields):
    out = b""
    for key, value in fields.items():
        content = key.encode() + b"=" + value.encode() + b"\n"
        size = len(content) + 2
        while True:
            candidate = str(size).encode() + b" " + content
            if len(candidate) == size:
                break
            size = len(candidate)
        out += candidate
    return out


def block(name, data, *, type=tarfile.REGTYPE, size=None):
    info = tarfile.TarInfo(name)
    info.type, info.size = type, len(data) if size is None else size
    return info.tobuf(format=tarfile.USTAR_FORMAT) + data + bytes((-len(data)) % 512)


@pytest.mark.parametrize("format", [tarfile.USTAR_FORMAT, tarfile.GNU_FORMAT, tarfile.PAX_FORMAT])
async def test_formats_precise_payloads_metadata_and_replay(attachment_site, tmp_path, format):
    name = "folder/" + ("long/" * 50 if format != tarfile.USTAR_FORMAT else "") + "é.csv"
    raw = bundle([(name, b"id,value\n001,caf\xc3\xa9\n"), ("empty.txt", b"")], format)
    source = await acquire(attachment_site, tmp_path, raw, "data.tar")
    out = tmp_path / "archive"
    final = extract_archives(request(source), out)
    assert final["accepted"] and final["states"] == {"complete": 2}
    members = rows(out / "members.jsonl")
    assert members[0]["entry"]["name"] == name
    assert members[0]["entry"]["tar"]["container"]["sha256"] == hashlib.sha256(raw).hexdigest()
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        assert [hashlib.sha256(archive.extractfile(i).read()).hexdigest() for i in archive] == [
            m["sha256"] for m in members
        ]
    assert all("tar_headers_framing" in f["result"]["integrity"] for f in rows(out / "files.jsonl"))
    assert len(rows(out / "source-associations.jsonl")) == 2
    req = request(source, max_expanded_bytes_per_run=1, max_member_bytes=1)
    req.tar.max_scan_bytes_per_run = 1
    again = extract_archives(req, out)
    assert again["accepted"] and again["members_replayed_this_run"] == 2
    assert again["tar_bytes_scanned_this_run"] == 0 and again["tar_scan_bytes_replayed_this_run"] == len(raw)
    assert not list((out / "staging").iterdir())


async def test_pax_global_local_size_override_and_raw_unknown_metadata(attachment_site, tmp_path):
    data = b'{"id":1}\n'
    raw = block("global", pax(uid="123", comment="retained"), type=tarfile.XGLTYPE)
    raw += block(
        "local",
        pax(path="real.jsonl", size=str(len(data)), uid="", **{"SCHILY.xattr.example": "retained"}),
        type=tarfile.XHDTYPE,
    )
    raw += block("placeholder", data, size=0)
    raw += block("next.txt", b"next") + bytes(1024)
    source = await acquire(attachment_site, tmp_path, raw, "data.tar")
    out = tmp_path / "archive"
    assert extract_archives(request(source), out)["accepted"]
    members = rows(out / "members.jsonl")
    assert members[0]["entry"]["declared_bytes"] == len(data)
    assert members[0]["entry"]["tar"]["header_size"] == 0
    assert members[0]["entry"]["tar"]["pax"]["uid"] == ""
    assert members[0]["entry"]["tar"]["deleted_pax_keywords"] == ["uid"]
    assert members[1]["entry"]["tar"]["pax"]["uid"] == b"123".hex()
    assert extract_archives(request(source), out)["accepted"]
    parsed = extract_jsonlines(JSONLinesRequest(source_dir=str(out)), tmp_path / "jsonl")
    assert parsed["accepted"] and parsed["rows"] == 1


async def test_duplicates_preserved_without_overwriting_and_explicit_reject(attachment_site, tmp_path):
    raw = bundle([("same.txt", b"one"), ("same.txt", b"two"), ("alias.txt", b"one")])
    source = await acquire(attachment_site, tmp_path, raw, "data.tar")
    out = tmp_path / "archive"
    final = extract_archives(request(source), out)
    assert final["accepted"] and final["members"] == 3 and final["unique_payloads"] == 2
    assert len(rows(out / "associations.jsonl")) == 3
    assert extract_archives(request(source), out)["members_replayed_this_run"] == 3
    req = request(source)
    req.tar.duplicate_names = "reject"
    assert extract_archives(req, tmp_path / "reject")["reason"] == "duplicate_or_ambiguous_member"
    with pytest.raises(ValueError, match="contract changed"):
        extract_archives(req, out)


async def test_directories_links_devices_and_unknown_types_are_evidence_not_disk_objects(
    attachment_site, tmp_path
):
    directory = tarfile.TarInfo("./")
    directory.type = tarfile.DIRTYPE
    link = tarfile.TarInfo("link")
    link.type = tarfile.SYMTYPE
    link.linkname = "/outside"
    hard = tarfile.TarInfo("hard")
    hard.type = tarfile.LNKTYPE
    hard.linkname = "good.csv"
    device = tarfile.TarInfo("device")
    device.type = tarfile.CHRTYPE
    fifo = tarfile.TarInfo("fifo")
    fifo.type = tarfile.FIFOTYPE
    unknown = tarfile.TarInfo("unknown")
    unknown.type = b"Z"
    raw = bundle(
        [
            (directory, b""),
            (link, b""),
            (hard, b""),
            (device, b""),
            (fifo, b""),
            (unknown, b"raw"),
            ("good.csv", b"1,2\n"),
        ]
    )
    source = await acquire(attachment_site, tmp_path, raw, "data.tar")
    out = tmp_path / "archive"
    final = extract_archives(request(source), out)
    assert not final["accepted"] and final["states"] == {"complete": 1, "failed": 5, "skipped": 1}
    assert rows(out / "members.jsonl")[0]["entry"]["name"] == "."
    assert not (out / "link").exists() and not (out / "good.csv").exists()
    selected = extract_archives(request(source, members=["*.csv"]), tmp_path / "selected")
    assert selected["accepted"] and selected["states"] == {"complete": 1, "skipped": 6}


@pytest.mark.parametrize(
    "mutate,reason",
    [
        (lambda b: b[:1024], "truncated_tar"),
        (lambda b: b[:1536], "truncated_tar"),
        (lambda b: b[:1024] + b"x" * 512, "invalid_tar_header"),
        (lambda b: b[:1536] + b"x" * 512, "tar_second_terminator_missing"),
        (lambda b: b + b"tail", "tar_nonzero_trailing_data"),
        (lambda b: b + b"\0", "tar_trailing_alignment"),
        (lambda b: b[:515] + b"x" + b[516:], "tar_nonzero_member_padding"),
    ],
)
async def test_invalid_container_never_commits_a_good_prefix(attachment_site, tmp_path, mutate, reason):
    source = await acquire(attachment_site, tmp_path, mutate(bundle([("one.txt", b"one")])), "data.tar")
    out = tmp_path / "archive"
    value = extract_archives(request(source), out)
    assert not value["accepted"] and value["reason"] == reason
    assert value["members"] == value["unique_payloads"] == 0
    assert not list((out / "staging").iterdir()) and not list((out / "payloads").iterdir())
    assert extract_archives(request(source), out)["archives_attempted_this_run"] == 0


@pytest.mark.parametrize(
    "limits,tar_limits,reason",
    [
        ({"max_member_bytes": 1}, {}, "archive_member_byte_budget"),
        ({"max_expanded_bytes": 1}, {}, "archive_declared_byte_budget"),
        ({"max_expanded_bytes_per_run": 1}, {}, "archive_run_byte_budget"),
        ({"max_output_bytes": 1}, {}, "archive_output_byte_budget"),
        ({}, {"max_scan_bytes_per_run": 1}, "tar_scan_byte_budget"),
        ({}, {"max_headers": 1}, "tar_header_count_budget"),
        ({}, {"max_extension_bytes": 1}, "tar_extension_byte_budget"),
        ({}, {"max_total_extension_bytes": 1}, "tar_total_extension_byte_budget"),
        ({}, {"max_pax_fields": 1}, "tar_pax_field_budget"),
        ({}, {"max_tail_bytes": 0}, "tar_tail_byte_budget"),
    ],
)
async def test_limits_resume_without_changing_selection(
    attachment_site, tmp_path, limits, tar_limits, reason
):
    info = tarfile.TarInfo("long/" * 40 + "data.txt")
    info.pax_headers = {"comment": "kept"}
    source = await acquire(attachment_site, tmp_path, bundle([(info, b"data")]), "data.tar")
    out = tmp_path / "archive"
    req = request(source, **limits)
    req.tar = TarOptions(**tar_limits)
    first = extract_archives(req, out)
    assert not first["accepted"] and first["reason"] == reason
    assert extract_archives(request(source), out)["accepted"]


async def test_member_budget_does_not_starve_later_entries(attachment_site, tmp_path):
    source = await acquire(
        attachment_site, tmp_path, bundle([(f"{i}.txt", str(i).encode()) for i in range(3)]), "data.tar"
    )
    out, req = tmp_path / "archive", request(source, max_members_per_run=1)
    results = [extract_archives(req, out) for _ in range(3)]
    assert [r["states"]["complete"] for r in results] == [1, 2, 3]
    assert results[-1]["accepted"] and [r["members_attempted_this_run"] for r in results] == [1, 1, 1]


async def test_gzip_tar_jsonlines_automatic_chain_with_preserved_prefix(file_site, tmp_path):
    from magic_scraper.acquisition import acquire_site
    from magic_scraper.acquisition_spec import AcquisitionRequest

    base, state = file_site
    raw = b"".join(
        (json.dumps({"id": i, "value": "café\u2028"}, ensure_ascii=False) + "\n").encode()
        for i in range(10003)
    )
    tar = bundle([("folder/data.jsonl", raw)])
    state["archive_payload"] = gzip.compress(tar, mtime=0)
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
            archive=dict(gzip=dict(logical_name="export.tar"), tar={}, nested_depth=2),
            jsonlines=dict(max_rows_per_run=226),
            follow_record_links=False,
        )
    )
    out = tmp_path / "workflow"
    first = await acquire_site(req, out)
    job = next(j for j in rows(out / "jobs.jsonl") if j["kind"] == "jsonlines")
    assert not first["pipeline_exhausted"] and job["result"]["rows"] == 226
    prefix = Path(job["artifacts"]["dataset"]["path"]).read_bytes()
    req.jsonlines.max_rows_per_run = 20000
    final = await acquire_site(req, out)
    assert final["pipeline_exhausted"], final
    jobs = rows(out / "jobs.jsonl")
    assert len([j for j in jobs if j["kind"] == "archive"]) == 2
    job = next(j for j in jobs if j["kind"] == "jsonlines")
    records = rows(job["artifacts"]["dataset"]["path"])
    assert len(records) == 10003 and b"".join(r["raw_line"].encode() for r in records) == raw
    assert Path(job["artifacts"]["dataset"]["path"]).read_bytes().startswith(prefix)
    hits = dict(state["hits"])
    again = await acquire_site(req, out)
    assert again["requests_this_run"] == again["stages_this_run"] == 0 and dict(state["hits"]) == hits


@pytest.mark.parametrize(
    "body,reason",
    [
        (b"0 x=y\n", "invalid_tar_pax_length"),
        (b"7 x=y\n", "invalid_tar_pax_record"),
        (b"6 x=yX", "invalid_tar_pax_record"),
        (b"6 x\x00=y\n", "invalid_tar_pax_record"),
        (pax(size="-1"), "invalid_tar_pax_size"),
        (pax(path="../outside"), "unsafe_member_name"),
        (pax(**{"GNU.sparse.map": "0,1"}), "unsupported_tar_sparse_format"),
    ],
)
async def test_pax_invalid_framing_sparse_and_paths_rejected(attachment_site, tmp_path, body, reason):
    raw = block("pax", body, type=tarfile.XHDTYPE) + block("file", b"x") + bytes(1024)
    source = await acquire(attachment_site, tmp_path, raw, "data.tar")
    result = extract_archives(request(source), tmp_path / "archive")
    assert not result["accepted"] and result["reason"] == reason
    assert result["unique_payloads"] == 0


async def test_extension_declared_size_rejected_before_body_read(attachment_site, tmp_path):
    info = tarfile.TarInfo("pax")
    info.type = tarfile.XHDTYPE
    info.size = 32 * 1024 * 1024
    raw = info.tobuf(format=tarfile.USTAR_FORMAT)
    source = await acquire(attachment_site, tmp_path, raw, "data.tar")
    result = extract_archives(request(source), tmp_path / "archive")
    assert result["reason"] == "tar_extension_byte_budget" and result["tar_bytes_scanned_this_run"] == 512


async def test_large_inventory_uses_bounded_sqlite_index_and_resumes_limit(attachment_site, tmp_path):
    import tracemalloc

    raw = bundle([(f"folder/{i}.txt", b"x") for i in range(3000)])
    source = await acquire(attachment_site, tmp_path, raw, "data.tar")
    req = request(source, members=["*.csv"], require_members=False)
    req.tar.max_index_bytes = 65536
    out = tmp_path / "archive"
    first = extract_archives(req, out)
    assert first["reason"] == "tar_index_storage_budget" and first["members"] == 0
    req.tar.max_index_bytes = 16 * 1024 * 1024
    tracemalloc.start()
    try:
        final = extract_archives(req, out)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert final["accepted"] and final["members"] == 3000 and final["states"] == {"skipped": 3000}
    assert peak < 8 * 1024 * 1024
    assert extract_archives(req, out)["accepted"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("data_offset", 0),
        ("header_size", 999),
        ("payload_sha256", "0" * 64),
        ("header_hex", "00"),
        ("global_chain_sha256", "0" * 64),
        ("physical_header_ordinal", 999),
    ],
)
async def test_resealed_tar_metadata_corruption_rejected(attachment_site, tmp_path, field, value):
    import sqlite3
    from magic_scraper.archive_state import row_value, member_id, seal, validate_members
    from magic_scraper.recipes import canonical

    raw = bundle([("data.txt", b"content")], pax_headers={"comment": "global"})
    source = await acquire(attachment_site, tmp_path, raw, "data.tar")
    out = tmp_path / "archive"
    req = request(source)
    assert extract_archives(req, out)["accepted"]
    with sqlite3.connect(out / "archive.sqlite3") as db:
        saved = row_value(
            db.execute("SELECT id,source,ordinal,body,status,sha,bytes,reason FROM members").fetchone()
        )
        saved["entry"]["tar"][field] = value
        saved["id"] = member_id(saved["source"], saved["entry"])
        db.execute(
            "UPDATE members SET id=?,body=?,seal=?", (saved["id"], canonical(saved["entry"]), seal(saved))
        )
        with pytest.raises(ValueError, match="TAR"):
            validate_members(db, req, lambda: None)


async def test_empty_tar_and_padding_policy_and_disabled_identity(attachment_site, tmp_path):
    assert "tar" not in ArchiveRequest(source_dir="x", gzip={}).model_dump()
    source = await acquire(attachment_site, tmp_path, bytes(10240), "empty.tar")
    req = request(source, require_members=False)
    assert extract_archives(req, tmp_path / "empty")["accepted"]
    assert extract_archives(req, tmp_path / "empty")["accepted"]
    other = tmp_path / "other"
    other.mkdir()
    raw = bytearray(bundle([("one.txt", b"one")]))
    raw[515] = 1
    source = await acquire(attachment_site, other, bytes(raw), "data.tar")
    req = request(source)
    req.tar.require_zero_member_padding = False
    assert extract_archives(req, other / "archive")["accepted"]
    assert extract_archives(req, other / "archive")["accepted"]


async def test_mixed_zip_gzip_tar_shared_payload_integrity(attachment_site, tmp_path):
    from magic_scraper.file_batch import download_batch
    from test_file_batch import manifest, options
    from test_archives import bundle as zip_bundle

    base, state = attachment_site
    data = b"1,2\n"
    for i, raw in enumerate(
        [bundle([("tar.csv", data)]), gzip.compress(data, mtime=0), zip_bundle([("zip.csv", data)])], 1
    ):
        state["data"][i] = raw
    plan = manifest(
        tmp_path / "manifest.jsonl",
        [
            {"url": base + f"/file/{i}", "name": name}
            for i, name in [(1, "data.tar"), (2, "gzip.csv.gz"), (3, "data.zip")]
        ],
    )
    source = tmp_path / "source"
    assert (await download_batch(plan, source, options()))["accepted"]
    req = request(source, gzip={}, max_output_bytes=len(data))
    out = tmp_path / "archive"
    final = extract_archives(req, out)
    assert final["accepted"] and final["unique_payloads"] == 1 and final["members"] == 3
    assert (
        rows(out / "files.jsonl")[0]["result"]["integrity"]
        == "verified_acquired_container_members_and_sha256"
    )
    assert len({r["result"]["integrity"] for r in rows(out / "associations.jsonl")}) == 3
    assert extract_archives(req, out)["members_replayed_this_run"] == 3


@pytest.mark.parametrize("key", ["path", "size"])
async def test_deleted_pax_name_or_size_never_falls_back_to_ignored_header(attachment_site, tmp_path, key):
    raw = (
        block("pax", pax(**{key: ""}), type=tarfile.XHDTYPE)
        + block("header.txt", b"bad fallback")
        + bytes(1024)
    )
    source = await acquire(attachment_site, tmp_path, raw, "data.tar")
    result = extract_archives(request(source), tmp_path / "archive")
    assert not result["accepted"] and result["reason"] == "unsupported_tar_deleted_" + key


async def test_global_pax_deletion_stays_explicit_for_later_members(attachment_site, tmp_path):
    raw = (
        block("global", pax(uid=""), type=tarfile.XGLTYPE) + block("a", b"a") + block("b", b"b") + bytes(1024)
    )
    source = await acquire(attachment_site, tmp_path, raw, "data.tar")
    out = tmp_path / "archive"
    assert extract_archives(request(source), out)["accepted"]
    assert all(m["entry"]["tar"]["deleted_pax_keywords"] == ["uid"] for m in rows(out / "members.jsonl"))
    assert extract_archives(request(source), out)["accepted"]


async def test_global_extension_metadata_budget_is_resumable(attachment_site, tmp_path):
    raw = block("global", pax(comment="kept" * 1000), type=tarfile.XGLTYPE) + block("a", b"a") + bytes(1024)
    source = await acquire(attachment_site, tmp_path, raw, "data.tar")
    out = tmp_path / "archive"
    first = extract_archives(request(source, max_metadata_bytes=4000), out)
    assert not first["accepted"] and first["reason"] == "tar_extension_metadata_budget"
    assert extract_archives(request(source), out)["accepted"]


async def test_raw_pax_values_and_explicit_filename_encoding(attachment_site, tmp_path):
    def record(key, value):
        data = key + b"=" + value + b"\n"
        size = len(data) + 2
        while True:
            raw = str(size).encode() + b" " + data
            if len(raw) == size:
                return raw
            size = len(raw)

    body = (
        pax(hdrcharset="BINARY")
        + record(b"path", b"caf\xe9.txt")
        + record(b"SCHILY.xattr.binary", b"\0\xff\xfe")
    )
    raw = block("pax", body, type=tarfile.XHDTYPE) + block("placeholder", b"content") + bytes(1024)
    source = await acquire(attachment_site, tmp_path, raw, "data.tar")
    assert extract_archives(request(source), tmp_path / "utf8")["reason"] == "unsupported_tar_text_encoding"
    req = request(source)
    req.tar.name_encoding = "latin-1"
    out = tmp_path / "latin1"
    assert extract_archives(req, out)["accepted"]
    value = rows(out / "members.jsonl")[0]["entry"]
    assert value["name"] == "café.txt" and value["tar"]["pax"]["SCHILY.xattr.binary"] == "00fffe"
    assert extract_archives(req, out)["accepted"]


async def test_extension_conflicts_and_orphan_metadata_remain_explicit(attachment_site, tmp_path):
    raw = (
        block("long", b"one.txt\0", type=tarfile.GNUTYPE_LONGNAME)
        + block("pax", pax(path="two.txt"), type=tarfile.XHDTYPE)
        + block("header", b"content")
        + bytes(1024)
    )
    source = await acquire(attachment_site, tmp_path, raw, "data.tar")
    assert (
        extract_archives(request(source), tmp_path / "archive")["reason"] == "conflicting_tar_name_extensions"
    )
    sub = tmp_path / "orphan"
    sub.mkdir()
    source = await acquire(
        attachment_site,
        sub,
        block("global", pax(comment="kept"), type=tarfile.XGLTYPE) + bytes(1024),
        "data.tar",
    )
    assert extract_archives(request(source), sub / "archive")["reason"] == "orphan_tar_extension"


async def test_gnu_base256_attributes_and_atime_not_mistaken_for_path_prefix(attachment_site, tmp_path):
    info = tarfile.TarInfo("file.txt")
    info.uid = 2**40
    info.mtime = -10
    info.size = 1
    header = bytearray(info.tobuf(format=tarfile.GNU_FORMAT))
    header[345:357] = b"00000000001\0"
    header[148:156] = b"        "
    header[148:156] = f"{sum(header):06o}\0 ".encode()
    raw = bytes(header) + b"x" + bytes(511) + bytes(1024)
    source = await acquire(attachment_site, tmp_path, raw, "data.tar")
    out = tmp_path / "archive"
    assert extract_archives(request(source), out)["accepted"]
    entry = rows(out / "members.jsonl")[0]["entry"]
    assert entry["name"] == "file.txt" and entry["tar"]["uid"] == 2**40 and entry["tar"]["mtime"] == -10
    assert extract_archives(request(source), out)["accepted"]


async def test_native_tar_mime_and_suffix_enter_download_frontier(tmp_path):
    from collections import Counter
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from magic_scraper.acquisition import acquire_site
    from magic_scraper.acquisition_spec import AcquisitionRequest

    hits = Counter()
    raw = bundle([("records.jsonl", b'{"id":1}\n')])

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            hits[self.path] += 1
            if self.path == "/":
                body = b'<a href="/data.tar">TAR</a><a href="/export">export</a>'
                ctype = "text/html"
            else:
                body = raw
                ctype = "application/x-tar"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        req = AcquisitionRequest.model_validate(
            dict(
                discovery=dict(
                    url=base + "/",
                    allow_private=True,
                    respect_robots=False,
                    delay=0,
                    conventional_documents=False,
                    recover_links=False,
                    max_depth=1,
                ),
                archive=dict(tar={}),
                jsonlines={},
                follow_record_links=False,
            )
        )
        result = await acquire_site(req, tmp_path / "workflow")
        assert result["pipeline_exhausted"], result
        jobs = rows(tmp_path / "workflow/jobs.jsonl")
        assert any(j["kind"] == "jsonlines" and j["result"]["rows"] == 1 for j in jobs)
        assert hits["/data.tar"] and hits["/export"]
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
