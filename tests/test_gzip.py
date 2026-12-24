import gzip
import hashlib
import io
import json
import struct
import zlib
from pathlib import Path

import pytest

from magic_scraper.archives import ArchiveRequest, extract_archives
from magic_scraper.archive_spec import ArchiveProblem
from magic_scraper.gzip_reader import decode_gzip
from magic_scraper.gzip_spec import GzipOptions
from magic_scraper.jsonl import JSONLinesRequest, extract_jsonlines
from test_delimited import acquire
from test_file_batch import attachment_site as attachment_site
from browser_file_fixture import file_site as file_site


def rows(path):
    return [json.loads(line) for line in Path(path).read_bytes().split(b"\n") if line]


def member(data, name=b"../../outside.jsonl", comment=b"", extra=b"", header_crc=True):
    flags = 8 | (16 if comment else 0) | (4 if extra else 0) | (2 if header_crc else 0)
    head = b"\x1f\x8b\x08" + bytes([flags]) + b"\0" * 4 + b"\0\xff"
    if extra:
        head += struct.pack("<H", len(extra)) + extra
    head += name + b"\0"
    if comment:
        head += comment + b"\0"
    if header_crc:
        head += struct.pack("<H", zlib.crc32(head) & 0xFFFF)
    body = zlib.compress(data, wbits=-15)
    return head + body + struct.pack("<II", zlib.crc32(data), len(data) & 0xFFFFFFFF)


def request(source, **kw):
    return ArchiveRequest(source_dir=str(source), gzip=GzipOptions(), **kw)


def test_chunked_headers_concatenation_empty_members_padding_and_read_bounds():
    data = bytes(range(256)) * 2000
    raw = member(data, name=b"x" * 90000, extra=b"a" * 65535, comment=b"c" * 90000)
    raw += b"\0" * 100003 + gzip.compress(b"", mtime=0) + gzip.compress(data, mtime=0) + b"\0" * 5

    class Bounded(io.BytesIO):
        def read(self, size=-1):
            assert 0 <= size <= 65536
            return super().read(size)

    chunks = []
    value = decode_gzip(Bounded(raw), chunks.append, GzipOptions(max_header_bytes=300000))
    assert b"".join(chunks) == data * 2 == gzip.decompress(raw)
    assert max(map(len, chunks)) <= 65536
    assert len(value["members"]) == 3 and value["zero_padding_bytes"] == 100008
    assert value["compressed_bytes"] == len(raw)
    assert value["compressed_sha256"] == hashlib.sha256(raw).hexdigest()
    assert value["sha256"] == hashlib.sha256(data * 2).hexdigest()


@pytest.mark.parametrize(
    "corrupt,reason",
    [
        (lambda b: b[:-8] + bytes([b[-8] ^ 1]) + b[-7:], "gzip_payload_crc_mismatch"),
        (lambda b: b[:-4] + b"\xff" * 4, "gzip_isize_mismatch"),
        (lambda b: b[:-1], "truncated_gzip"),
        (lambda b: b + b"not gzip!!", "invalid_or_unsupported_gzip_header"),
        (lambda b: b"\0" + b, "invalid_or_unsupported_gzip_header"),
        (lambda b: b[:3] + b"\xe0" + b[4:], "invalid_or_unsupported_gzip_header"),
        (lambda b: b[:10] + b"\xff" * 8 + b[18:], "invalid_gzip_deflate"),
    ],
)
async def test_invalid_stream_never_commits_derived_prefix(attachment_site, tmp_path, corrupt, reason):
    source = await acquire(
        attachment_site, tmp_path, corrupt(gzip.compress(b'{"id":1}\n' * 1000, mtime=0)), "data.jsonl.gz"
    )
    out = tmp_path / "archive"
    first = extract_archives(request(source), out)
    assert not first["accepted"] and first["reason"] == reason
    assert first["members"] == first["unique_payloads"] == 0
    assert not list((out / "staging").iterdir()) and not list((out / "payloads").iterdir())
    assert extract_archives(request(source), out)["archives_attempted_this_run"] == 0
    assert extract_archives(request(source, retry_failed=True), out)["archives_attempted_this_run"] == 1


def test_optional_header_crc_is_verified():
    raw = bytearray(member(b"abc", name=b"x"))
    raw[12] ^= 1
    with pytest.raises(ArchiveProblem, match="gzip_header_crc_mismatch"):
        decode_gzip(io.BytesIO(raw), lambda _: None, GzipOptions())


@pytest.mark.parametrize(
    "limits,policy,reason",
    [
        ({"max_member_bytes": 2}, {}, "archive_member_byte_budget"),
        ({"max_expanded_bytes": 2}, {}, "archive_expanded_byte_budget"),
        ({"max_expanded_bytes_per_run": 2}, {}, "archive_run_byte_budget"),
        ({"max_output_bytes": 2}, {}, "archive_output_byte_budget"),
        ({"max_compression_ratio": 1}, {}, "archive_compression_ratio_budget"),
        ({}, {"max_members": 1}, "gzip_member_count_budget"),
        ({}, {"max_padding_bytes": 1}, "gzip_padding_byte_budget"),
        ({}, {"max_header_bytes": 10}, "gzip_header_byte_budget"),
        ({}, {"max_metadata_bytes": 1024}, "gzip_metadata_byte_budget"),
    ],
)
async def test_budgets_resume_from_original_and_completed_replay_is_separate(
    attachment_site, tmp_path, limits, policy, reason
):
    data = b'{"id":1}\n' * 1000
    raw = member(data, comment=b"a" * 1000) + b"\0" * 2 + member(b"last\n")
    source = await acquire(attachment_site, tmp_path, raw, "data.jsonl.gz")
    out = tmp_path / "archive"
    req = request(source, **limits)
    req.gzip = GzipOptions(**policy)
    first = extract_archives(req, out)
    assert not first["accepted"] and first["reason"] == reason
    assert first["unique_payloads"] == 0 and not list((out / "staging").iterdir())
    final = extract_archives(request(source), out)
    assert final["accepted"] and final["members_added_this_run"] == 1
    again = extract_archives(request(source, max_expanded_bytes_per_run=1, max_member_bytes=1), out)
    assert again["accepted"] and again["expanded_bytes_read_this_run"] == 0
    assert again["member_bytes_replayed_this_run"] == len(data) + 5


async def test_jsonlines_exact_prefix_provenance_offsets_and_reuse(attachment_site, tmp_path):
    data = b"".join(
        (json.dumps({"id": i, "value": "café\u2028\u2029\u0085"}, ensure_ascii=False) + "\n").encode()
        for i in range(10003)
    )
    raw = member(data[:12345]) + member(data[12345:])
    source = await acquire(attachment_site, tmp_path, raw, "export.jsonl.gz")
    out, parsed = tmp_path / "archive", tmp_path / "parsed"
    result = extract_archives(request(source), out)
    assert result["accepted"] and result["members"] == 1
    entry = rows(out / "members.jsonl")[0]["entry"]
    assert entry["name"] == "export.jsonl" and entry["size_basis"] == "verified_decompression"
    assert len(entry["gzip"]["members"]) == 2
    assert len(rows(out / "source-associations.jsonl")) == 2
    assert not (tmp_path / "outside.jsonl").exists()
    file = rows(out / "files.jsonl")[0]
    assert "gzip" in file["result"]["integrity"] and Path(file["file"]).read_bytes() == data
    req = JSONLinesRequest(source_dir=str(out), max_rows_per_run=226)
    assert extract_jsonlines(req, parsed)["rows"] == 226
    prefix = (parsed / "records.jsonl").read_bytes()
    req.max_rows_per_run = 20000
    final = extract_jsonlines(req, parsed)
    assert final["accepted"] and final["rows"] == 10003
    records = rows(parsed / "records.jsonl")
    assert (parsed / "records.jsonl").read_bytes().startswith(prefix)
    assert b"".join(v["raw_line"].encode() for v in records) == data
    assert records[-1]["_source"]["byte_end"] == len(data)
    assert extract_archives(request(source), out)["members_replayed_this_run"] == 1
    assert extract_jsonlines(req, parsed)["lines_added_this_run"] == 0


async def test_ambiguous_aliases_require_declared_name_or_explicit_source_selection(
    attachment_site, tmp_path
):
    from magic_scraper.file_batch import download_batch
    from test_file_batch import manifest, options

    base, state = attachment_site
    state["data"][1] = gzip.compress(b"1,2\n", mtime=0)
    plan = manifest(
        tmp_path / "manifest.jsonl",
        [{"url": base + "/file/1", "name": n} for n in ("one.csv.gz", "two.csv.gz")],
    )
    source = tmp_path / "source"
    assert (await download_batch(plan, source, options()))["accepted"]
    out = tmp_path / "ambiguous"
    assert extract_archives(request(source), out)["reason"] == "gzip_logical_name_ambiguous"
    explicit = request(source)
    explicit.gzip.logical_name = "records.csv"
    with pytest.raises(ValueError, match="contract changed"):
        extract_archives(explicit, out)
    assert extract_archives(explicit, tmp_path / "declared")["accepted"]
    assert extract_archives(request(source, include=["two.csv.gz"]), tmp_path / "selected")["accepted"]


async def test_opt_in_default_zip_compatibility_and_unselected_checksums(attachment_site, tmp_path):
    from test_archives import bundle

    source = await acquire(attachment_site, tmp_path, bundle([("a.txt", b"a")]), "data.zip")
    req = ArchiveRequest(source_dir=str(source))
    assert "gzip" not in req.model_dump() and "gzip" not in req.identity()
    assert extract_archives(req, tmp_path / "zip")["accepted"]
    assert (
        rows(tmp_path / "zip/files.jsonl")[0]["result"]["integrity"]
        == "verified_acquired_zip_member_crc_and_sha256"
    )
    sub = tmp_path / "gz"
    sub.mkdir()
    raw = gzip.compress(b"1,2\n", mtime=0)
    source = await acquire(attachment_site, sub, raw, "data.csv.gz")
    with pytest.raises(ValueError, match="No selected acquired ZIP"):
        extract_archives(ArchiveRequest(source_dir=str(source)), sub / "disabled")
    selected = request(source, members=["*.jsonl"], require_members=False)
    assert extract_archives(selected, sub / "unselected")["accepted"]
    assert rows(sub / "unselected/members.jsonl")[0]["status"] == "skipped"
    assert not rows(sub / "unselected/files.jsonl")


async def test_automatic_magic_gzip_handoff_precedes_explicit_jsonl_selection(file_site, tmp_path):
    from magic_scraper.acquisition import acquire_site
    from magic_scraper.acquisition_spec import AcquisitionRequest

    base, state = file_site
    data = b'{"id":1}\n{"id":2}\n'
    state["archive_payload"] = gzip.compress(data, mtime=0)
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
            archive=dict(gzip=dict(logical_name="export.jsonl")),
            jsonlines=dict(include=["*"]),
            follow_record_links=False,
        )
    )
    out = tmp_path / "workflow"
    result = await acquire_site(req, out)
    assert result["pipeline_exhausted"], result
    jobs = rows(out / "jobs.jsonl")
    archive = next(j for j in jobs if j["kind"] == "archive")
    parsed = next(j for j in jobs if j["kind"] == "jsonlines")
    assert archive["result"]["accepted"] and parsed["result"]["rows"] == 2
    assert (
        b"".join(r["raw_line"].encode() for r in rows(Path(parsed["artifacts"]["dataset"]["path"]))) == data
    )
    hits = dict(state["hits"])
    req.archive.gzip.max_members = 20000
    again = await acquire_site(req, out)
    assert again["stages_this_run"] == again["requests_this_run"] == 0 and dict(state["hits"]) == hits


@pytest.mark.parametrize("step", [1, 2, 9, 65536])
def test_short_reads_preserve_concatenated_member_positions(step):
    raw = member(b"abc") + b"\0" * 3 + member(b"def")

    class Fragmented(io.BytesIO):
        def read(self, size=-1):
            assert size >= 0
            return super().read(min(step, size))

    chunks = []
    result = decode_gzip(Fragmented(raw), chunks.append, GzipOptions())
    assert b"".join(chunks) == b"abcdef"
    assert result["compressed_bytes"] == len(raw)
    assert result["members"][1]["compressed_start"] == len(member(b"abc")) + 3


async def test_bad_unselected_stream_and_failed_source_do_not_starve_good_gzip(attachment_site, tmp_path):
    from magic_scraper.file_batch import download_batch
    from test_file_batch import manifest, options

    base, state = attachment_site
    state["data"][1] = gzip.compress(b"bad", mtime=0)[:-1]
    state["data"][2] = gzip.compress(b"good", mtime=0)
    plan = manifest(
        tmp_path / "manifest.jsonl", [{"url": base + f"/file/{i}", "name": f"{i}.txt.gz"} for i in (1, 2)]
    )
    source, out = tmp_path / "source", tmp_path / "archive"
    assert (await download_batch(plan, source, options()))["accepted"]
    req = request(source, max_archives_per_run=1)
    for _ in range(3):
        final = extract_archives(req, out)
    assert not final["accepted"] and final["states"] == {"complete": 1}
    assert Path(rows(out / "files.jsonl")[0]["file"]).read_bytes() == b"good"
    skipped = extract_archives(request(source, members=["*.csv"], require_members=False), tmp_path / "skip")
    assert not skipped["accepted"] and skipped["reason"] == "truncated_gzip"


async def test_deduplicated_zip_and_gzip_provenance_never_claims_zip_crc_for_gzip(attachment_site, tmp_path):
    from magic_scraper.file_batch import download_batch
    from test_file_batch import manifest, options
    from test_archives import bundle

    base, state = attachment_site
    data = b"1,2\n"
    state["data"][1], state["data"][2] = gzip.compress(data, mtime=0), bundle([("zip.csv", data)])
    plan = manifest(
        tmp_path / "manifest.jsonl",
        [{"url": base + f"/file/{i}", "name": name} for i, name in [(1, "gzip.csv.gz"), (2, "data.zip")]],
    )
    source, out = tmp_path / "source", tmp_path / "archive"
    assert (await download_batch(plan, source, options()))["accepted"]
    final = extract_archives(request(source, max_output_bytes=len(data)), out)
    assert final["accepted"] and final["unique_payloads"] == 1 and final["payload_storage_bytes"] == len(data)
    assert (
        rows(out / "files.jsonl")[0]["result"]["integrity"]
        == "verified_acquired_container_members_and_sha256"
    )
    assert len({r["result"]["integrity"] for r in rows(out / "associations.jsonl")}) == 2
    assert (
        extract_archives(request(source, max_output_bytes=len(data)), out)["members_replayed_this_run"] == 2
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("compressed_start", 1),
        ("logical_end", 99),
        ("header_crc16", 1),
        ("crc32", -1),
        ("isize", 999),
        ("header_hex", "00"),
    ],
)
async def test_resealed_gzip_provenance_corruption_is_rejected(attachment_site, tmp_path, field, value):
    import sqlite3
    from magic_scraper.archive_state import row_value, member_id, seal, validate_members
    from magic_scraper.recipes import canonical

    source = await acquire(attachment_site, tmp_path, member(b"abc"), "data.txt.gz")
    out, req = tmp_path / "archive", request(source)
    assert extract_archives(req, out)["accepted"]
    with sqlite3.connect(out / "archive.sqlite3") as db:
        saved = row_value(
            db.execute("SELECT id,source,ordinal,body,status,sha,bytes,reason FROM members").fetchone()
        )
        saved["entry"]["gzip"]["members"][0][field] = value
        saved["id"] = member_id(saved["source"], saved["entry"])
        db.execute(
            "UPDATE members SET id=?,body=?,seal=?", (saved["id"], canonical(saved["entry"]), seal(saved))
        )
        with pytest.raises(ValueError, match="Gzip"):
            validate_members(db, req, lambda: None)


async def test_padding_policy_is_semantic_and_tgz_retains_tar_without_extracting_it(
    attachment_site, tmp_path
):
    raw = gzip.compress(b"tar bytes", mtime=0) + b"\0"
    source = await acquire(attachment_site, tmp_path, raw, "data.tgz")
    out = tmp_path / "archive"
    strict = request(source)
    strict.gzip.allow_zero_padding = False
    assert extract_archives(strict, out)["reason"] == "gzip_zero_padding_rejected"
    with pytest.raises(ValueError, match="contract changed"):
        extract_archives(request(source), out)
    good = tmp_path / "allowed"
    assert extract_archives(request(source), good)["accepted"]
    assert rows(good / "files.jsonl")[0]["item"]["name"] == "data.tar"


def test_large_expansion_does_not_buffer_the_logical_file():
    import tracemalloc

    data = b"a" * (20 * 1024 * 1024)
    expected = hashlib.sha256(data).hexdigest()
    compressed = gzip.compress(data, mtime=0)
    del data
    hashed = hashlib.sha256()
    tracemalloc.start()
    try:
        receipt = decode_gzip(io.BytesIO(compressed), hashed.update, GzipOptions())
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert hashed.hexdigest() == receipt["sha256"] == expected
    assert receipt["expanded_bytes"] == 20 * 1024 * 1024
    assert peak < 2 * 1024 * 1024
