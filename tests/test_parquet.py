"""Real acquired Parquet files, exact rows/binaries, interruption and integrity checks."""

import asyncio
import hashlib
import json
import sqlite3
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from filelock import FileLock

from magic_scraper.file_batch import download_batch
from magic_scraper.parquet import ParquetJob, ParquetRequest, extract_parquet
from magic_scraper.reconcile import ReconcileRequest, reconcile
from test_file_batch import attachment_site as attachment_site
from test_file_batch import manifest, options, rows

pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")


def payload(table, group=17):
    stream = pa.BufferOutputStream()
    pq.write_table(table, stream, row_group_size=group, write_page_checksum=True)
    return stream.getvalue().to_pybytes()


def table(count=311):
    return pa.table(
        {
            "id": range(count),
            "name": [f"row é {i}" for i in range(count)],
            "media": [b"" if i % 7 == 0 else bytes([i % 17]) * (i % 29 + 1) for i in range(count)],
            "nested": [{"tags": ["a", str(i)], "missing": None} for i in range(count)],
        }
    )


async def acquire(site, path, data=None, name="data.parquet", alias=None):
    base, state = site
    state["data"][1] = data if isinstance(data, bytes) else payload(table() if data is None else data)
    state["data"][2] = b"notes\n"
    m = manifest(
        path / "manifest.jsonl",
        [
            {
                "url": base + "/file/1",
                "name": name,
                "expected_sha256": hashlib.sha256(state["data"][1]).hexdigest(),
                "provenance": {"record": 1},
            },
            {
                "url": base + "/file/1",
                "name": name,
                "expected_sha256": hashlib.sha256(state["data"][1]).hexdigest(),
                "provenance": {"record": 2},
            },
            {"url": base + "/file/2", "name": "notes.txt"},
        ],
    )
    if alias:
        entries = rows(m)
        entries[1]["name"] = alias
        manifest(m, entries)
    source = path / "source"
    assert (await download_batch(m, source, options()))["accepted"]
    return source


def request(source, **kwargs):
    return ParquetRequest(source_dir=str(source), **kwargs)


def unpack(value, pack):
    if isinstance(value, dict):
        if set(value) == {"$binary"}:
            blob = value["$binary"]
            raw = pack[blob["offset"] : blob["offset"] + blob["bytes"]]
            assert hashlib.sha256(raw).hexdigest() == blob["sha256"]
            return raw
        return {k: unpack(v, pack) for k, v in value.items()}
    if isinstance(value, list):
        return [unpack(v, pack) for v in value]
    return value


async def test_exact_rows_binary_pack_and_sub_batch_resume(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path)
    out = tmp_path / "extracted"
    first = extract_parquet(request(source, max_rows_per_run=7), out)
    assert first["rows"] == 7 and not first["accepted"]
    second = extract_parquet(request(source, max_rows_per_run=19, batch_rows=11), out)
    assert second["rows"] == 26 and second["rows_added_this_run"] == 19
    final = extract_parquet(request(source), out)
    assert final["accepted"] and final["rows"] == final["expected_rows"] == 311
    saved = rows(out / "records.jsonl")
    pack = (out / "blobs.bin").read_bytes()
    assert [unpack(r["record"], pack) for r in saved] == table().to_pylist()
    for i, row in enumerate(saved):
        assert row["_source"]["row_in_file"] == i + 1
        assert row["_source"]["row_group"] == i // 17
        assert row["_source"]["row_in_group"] == i % 17 + 1
    assert len(rows(out / "associations.jsonl")) == 3
    assert len(rows(out / "sources.jsonl")) == 2
    before = (out / "records.jsonl").read_bytes()
    assert extract_parquet(request(source), out)["rows_added_this_run"] == 0
    assert (out / "records.jsonl").read_bytes() == before


async def test_types_preserve_precision_duplicate_map_keys_and_nulls(attachment_site, tmp_path):
    data = pa.table(
        {
            "big": pa.array([2**64 - 1], type=pa.uint64()),
            "money": pa.array([Decimal("12345678901234567890.123456789")], type=pa.decimal128(30, 9)),
            "clock": pa.array([1234567890123456789], type=pa.timestamp("ns", "UTC")),
            "duration": pa.array([123456789], type=pa.duration("ns")),
            "float": [float("nan")],
            "map": pa.array([[("a", 1), ("a", 2)]], type=pa.map_(pa.string(), pa.int64())),
            "dictionary": pa.array(["value"]).dictionary_encode(),
            "fixed": pa.array([[1, 2]], type=pa.list_(pa.int32(), 2)),
            "empty": pa.array([None], type=pa.string()),
        }
    )
    source = await acquire(attachment_site, tmp_path, data)
    out = tmp_path / "extracted"
    assert extract_parquet(request(source), out)["accepted"]
    row = rows(out / "records.jsonl")[0]["record"]
    assert row["big"] == 2**64 - 1
    assert row["money"] == {"$decimal": "12345678901234567890.123456789"}
    assert row["clock"]["$temporal"]["value"] == 1234567890123456789
    assert row["duration"]["$temporal"]["value"] == 123456789
    assert row["float"] == {"$float": "nan"}
    assert row["map"] == {"$map": [["a", 1], ["a", 2]]}
    assert row["dictionary"] == "value" and row["fixed"] == [1, 2] and row["empty"] is None


@pytest.mark.parametrize(
    "target",
    [
        "source_bytes",
        "source_catalog",
        "download_receipt",
        "source_contract",
        "record",
        "cursor",
        "pack",
        "source_seal",
    ],
)
async def test_rejects_corruption(attachment_site, tmp_path, target):
    source = await acquire(attachment_site, tmp_path)
    out = tmp_path / "extracted"
    assert extract_parquet(request(source), out)["accepted"]
    acquired = next(r for r in rows(source / "files.jsonl") if r["item"]["name"].endswith("parquet"))
    if target == "source_bytes":
        with Path(acquired["file"]).open("r+b") as stream:
            stream.write(b"BAD!")
    elif target == "source_catalog":
        with (source / "associations.jsonl").open("a") as stream:
            stream.write("{}\n")
    elif target == "download_receipt":
        path = Path(acquired["file"] + ".download.json")
        value = json.loads(path.read_text())
        value["source_hash"] = "0" * 64
        path.write_text(json.dumps(value))
    elif target == "source_contract":
        with sqlite3.connect(source / "files.sqlite3") as db:
            db.execute("UPDATE tasks SET contract='changed'")
    elif target == "pack":
        with (out / "blobs.bin").open("r+b") as stream:
            stream.write(b"BAD!")
    else:
        with sqlite3.connect(out / "extract.sqlite3") as db:
            db.execute(
                {
                    "record": "UPDATE records SET body='{}' WHERE file_row=1",
                    "cursor": "UPDATE groups SET next_row=next_row+1",
                    "source_seal": "UPDATE sources SET seal='bad'",
                }[target]
            )
    with pytest.raises(ValueError):
        extract_parquet(request(source), out)


@pytest.mark.parametrize(
    "limit,value",
    [("max_blob_bytes", 1), ("max_batch_bytes", 1024), ("max_output_bytes", 100), ("max_record_bytes", 128)],
)
async def test_bounds_never_accept_partial_data(attachment_site, tmp_path, limit, value):
    data = pa.table({"large": ["x" * 2000] * 40}) if limit == "max_batch_bytes" else None
    source = await acquire(attachment_site, tmp_path, data)
    out = tmp_path / "extracted"
    if limit == "max_record_bytes":
        with pytest.raises(ValueError, match="record exceeds"):
            extract_parquet(request(source, **{limit: value}), out)
    else:
        result = extract_parquet(request(source, **{limit: value}), out)
        assert not result["accepted"] and result["rows"] < 311
    assert extract_parquet(request(source), out)["accepted"]


async def test_row_group_and_input_bounds(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path, pa.table({"x": ["x" * 5000]}))
    with pytest.raises(ValueError, match="row group"):
        extract_parquet(request(source, max_row_group_bytes=1024), tmp_path / "out")
    assert extract_parquet(request(source), tmp_path / "out")["accepted"]
    with pytest.raises(ValueError, match="max_input_bytes"):
        extract_parquet(request(source, max_input_bytes=1), tmp_path / "other")


@pytest.mark.parametrize("kind", ["footer", "duplicate_fields", "encrypted"])
async def test_malformed_or_unsupported_files_fail_explicitly(attachment_site, tmp_path, kind):
    data = {
        "footer": b"PAR1bad-data",
        "encrypted": b"PARE" + b"x" * 30,
        "duplicate_fields": pa.Table.from_arrays([pa.array([1]), pa.array([2])], names=["x", "x"]),
    }[kind]
    source = await acquire(attachment_site, tmp_path, data)
    with pytest.raises(ValueError, match="footer|Duplicate|encrypted"):
        extract_parquet(request(source), tmp_path / "out")


async def test_magic_detection_without_filename_extension(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path, name="download")
    result = extract_parquet(request(source), tmp_path / "out")
    assert result["accepted"] and result["rows"] == 311


async def test_selection_considers_every_file_alias(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path, name="download", alias="data.parquet")
    result = extract_parquet(request(source, include=["*.parquet"]), tmp_path / "out")
    assert result["accepted"] and result["rows"] == 311


async def test_transaction_failure_rolls_back_rows_blobs_and_cursor(attachment_site, tmp_path, monkeypatch):
    source = await acquire(attachment_site, tmp_path)
    out = tmp_path / "extracted"
    original, calls = ParquetJob.blob, 0

    def fail(self, data):
        nonlocal calls
        calls += 1
        result = original(self, data)
        if calls == 13:
            raise RuntimeError("injected interruption after binary write")
        return result

    with monkeypatch.context() as scoped:
        scoped.setattr(ParquetJob, "blob", fail)
        with pytest.raises(RuntimeError, match="injected"):
            extract_parquet(request(source, batch_rows=5), out)
    with sqlite3.connect(out / "extract.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM records").fetchone()[0] == 10
    assert extract_parquet(request(source), out)["accepted"]
    pack = (out / "blobs.bin").read_bytes()
    assert [unpack(r["record"], pack) for r in rows(out / "records.jsonl")] == table().to_pylist()


async def test_locks_selection_empty_file_and_contract_change(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path, pa.table({"x": pa.array([], type=pa.int64())}))
    out = tmp_path / "empty"
    with FileLock(source / "files.lock"):
        assert extract_parquet(request(source), out)["status"] == "busy"
    assert extract_parquet(request(source), out)["accepted"]
    assert rows(out / "records.jsonl") == []
    with pytest.raises(ValueError, match="contract changed"):
        extract_parquet(request(source, include=["*.parquet"]), out)
    with pytest.raises(ValueError, match="No selected Parquet"):
        extract_parquet(request(source, include=["*.txt"]), tmp_path / "none")


async def test_partial_and_complete_extraction_reconciliation(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path)
    out = tmp_path / "extracted"
    extract_parquet(request(source, max_rows_per_run=7), out)
    partial = reconcile(
        ReconcileRequest(reference={"path": str(out)}, candidate={"path": str(out)}),
        tmp_path / "partial-compare",
    )
    assert not partial["accepted"]
    assert extract_parquet(request(source), out)["accepted"]
    reference = tmp_path / "reference.jsonl"
    reference.write_text("".join(json.dumps({"id": i, "name": f"row é {i}"}) + "\n" for i in range(311)))
    spec = ReconcileRequest(
        reference={"path": str(reference)},
        candidate={"path": str(out), "fields": {"id": "/id", "name": "/name"}},
        require_complete_sources=False,
        identity_paths=["/id"],
        require_unique_identities=True,
    )
    result = reconcile(spec, tmp_path / "compare")
    assert result["accepted"], result
    with (out / "blobs.bin").open("r+b") as stream:
        stream.write(b"changed")
    damaged = reconcile(spec, tmp_path / "compare")
    assert not damaged["accepted"] and "binary" in damaged["reason"]


async def test_cli_killed_during_extraction_resumes_exact_rows(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path, table(30_000))
    out = tmp_path / "killed"
    spec = tmp_path / "spec.json"
    spec.write_text(request(source, batch_rows=32).model_dump_json())
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "from magic_scraper.cli import main; main()",
        "extract-parquet",
        "--spec",
        str(spec),
        "--out",
        str(out),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        for _ in range(1000):
            if (out / "extract.sqlite3").exists():
                try:
                    with sqlite3.connect(out / "extract.sqlite3") as db:
                        if db.execute("SELECT count(*) FROM records").fetchone()[0] > 100:
                            process.kill()
                            break
                except sqlite3.OperationalError:
                    pass
            if process.returncode is not None:
                pytest.fail("Extraction process ended before interruption")
            await asyncio.sleep(0.01)
        else:
            pytest.fail("No committed extraction checkpoint")
        await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
            await process.communicate()
    result = extract_parquet(request(source), out)
    assert result["accepted"] and result["rows"] == 30_000
    pack = (out / "blobs.bin").read_bytes()
    assert [unpack(r["record"], pack) for r in rows(out / "records.jsonl")] == table(30_000).to_pylist()
