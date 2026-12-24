"""Exercise the saved-result export contract without network access."""

import asyncio
import csv
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from threading import Event
import tracemalloc

import pytest

from magic_scraper import keychain_results as store, page_export
from magic_scraper.keychain import read_result


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "ROOT", tmp_path / "state")
    monkeypatch.chdir(tmp_path)


def saved(sections, **index):
    path = store.start_run()
    store.save_index(path, index, store.write_sections(path, sections))
    return path


def read_pair(receipt):
    document = Path(receipt["json_path"])
    table = Path(receipt["csv_path"])
    folder = Path(receipt["export_dir"])
    assert document.parent == table.parent == folder
    assert set(folder.iterdir()) == {document, table}
    if os.name == "posix":
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
        for path in (document, table):
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
    content = json.loads(document.read_text(encoding="utf-8"))
    with table.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream)
        assert len(set(reader.fieldnames)) == len(reader.fieldnames)
        rows = list(reader)
    assert len(rows) == len(content["records"]) == receipt["rows"] == content["row_count"]
    assert all(row[receipt["fetched_at_column"]] == receipt["fetched_at"] for row in rows)
    return content, rows


async def test_csv_distinguishes_literal_nested_and_late_paths(tmp_path):
    source = [
        {"id": 1, "offer.price": "19.00", "offer": {"price": "15.00"}},
        {"id": 2, "offer.price": "7.00", "": {"price": 0}, r"\0": {"price": 99}},
        {"id": 3, "offer": {"price": "0.00"}, "fetched_at": "source time", "_fetched_at": False},
        {"id": 4, r"offer\.price": "6.00", 'a,"b\r\n': "x\ry\n☕", "tags": [], "details": {}},
    ]
    run = saved({"records": source})
    result = await read_result(run.name, section="records", output_dir=str(tmp_path), limit=1)
    assert len(result["rows"]) == 1
    receipt = result["exported"]
    data, rows = read_pair(receipt)
    assert data["records"] == source
    assert receipt["fetched_at_column"] == "__fetched_at"
    assert rows[0]["offer.price"] == "15.00" and rows[0][r"offer\.price"] == "19.00"
    assert rows[1]["offer.price"] == "" and rows[1][r"offer\.price"] == "7.00"
    assert rows[1][r"\0.price"] == "0" and rows[1][r"\\0.price"] == "99"
    assert rows[2]["offer.price"] == "0.00" and rows[2][r"offer\.price"] == ""
    assert rows[2]["fetched_at"] == "source time" and rows[0]["fetched_at"] == ""
    assert rows[3][r"offer\\\.price"] == "6.00"
    assert rows[3]['a,"b\r\n'] == "x\ry\n☕"
    assert rows[3]["tags"] == "[]" and rows[3]["details"] == "{}"


@pytest.mark.parametrize("section", ["", "pages", "review_records", "raw_records"])
async def test_strict_hold_still_applies_when_reopening_a_run(section):
    run = saved(
        {"pages": [{"page": 1}], "review_records": [{"price": None}], "raw_records": [{"price": 1}]},
        strict={"accepted": False, "released_rows": 0},
        status="partial",
    )
    assert (await read_result(run.name, "review_records"))["rows"] == [{"price": None}]
    with pytest.raises(ValueError, match="review required"):
        await read_result(run.name, section, out_prefix="retry")
    assert not Path("data").exists()


@pytest.mark.parametrize("section", ["records", "text", "links"])
async def test_preserve_normal_exports_and_redaction(section):
    source = ["α", "β"] if section == "text" else [{"url": "https://example.org/?token=private-value"}]
    run = saved({section: source}, url="https://example.org/?token=private-value")
    result = await read_result(run.name, output_dir="export")
    data, rows = read_pair(result["exported"])
    assert "private-value" not in str((data, rows))
    assert data["section"] == section
    if section == "text":
        assert [r["text"] for r in rows] == source and rows[-1]["line"] == "2"


def test_late_column_and_fixed_width_memory_bound():
    def records():
        for i in range(9000):
            yield {"row_id": i, "item": {"name": "x" * 400}}
        yield {"row_id": 9000, "late": "yes"}

    run = saved({"records": records()})
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        receipt = page_export.export_run(run.name, output_dir="export")
        if not tracing:
            assert tracemalloc.get_traced_memory()[1] < 3 * 1024 * 1024
    finally:
        if not tracing:
            tracemalloc.stop()
    with open(receipt["csv_path"], newline="", encoding="utf-8") as table:
        reader = csv.DictReader(table)
        assert next(reader)["late"] == ""
        for row in reader:
            pass
        assert row["row_id"] == "9000" and row["late"] == "yes"


@pytest.mark.parametrize("damage", ["rows", "bytes", "sha256", "run_id"])
def test_bad_receipt_never_publishes(damage):
    run = saved({"records": [{"n": 1}]})
    index = store.load_index(run)
    if damage == "run_id":
        index["run_id"] = "0" * 32
    else:
        index["sections"]["records"][damage] = 0 if damage != "sha256" else "0" * 64
    (run / "index.json").write_text(json.dumps(index))
    with pytest.raises(ValueError):
        page_export.export_run(run.name, output_dir="export")
    assert not list(Path("export").glob("*"))


def test_input_replaced_during_export_does_not_publish(monkeypatch):
    run = saved({"records": [{"n": 1}]})
    write = page_export._write_pair

    def mutate(*args):
        timestamp = write(*args)
        (run / "replacement").write_bytes(b'{"n":2}\n')
        os.replace(run / "replacement", run / "records.jsonl")
        return timestamp

    monkeypatch.setattr(page_export, "_write_pair", mutate)
    with pytest.raises((ValueError, OSError)):
        page_export.export_run(run.name, output_dir="export")
    assert not list(Path("export").iterdir())


@pytest.mark.parametrize("failure", ["write", "json", "csv", "publish"])
def test_interrupted_exports_leave_no_partial_files(monkeypatch, failure):
    run = saved({"records": [{"n": 1}, {"n": 2}]})
    sync = os.fsync
    rename = os.rename
    encode = page_export.encode
    syncs = 0

    def fail_sync(fd):
        nonlocal syncs
        syncs += 1
        if (failure, syncs) in {("json", 1), ("csv", 2)}:
            raise OSError("simulated interruption")
        sync(fd)

    def fail_rename(src, dest):
        if failure == "publish":
            raise OSError("simulated interruption")
        rename(src, dest)

    def fail_encode(obj):
        if failure == "write" and obj == {"n": 2}:
            raise OSError("simulated interruption")
        return encode(obj)

    monkeypatch.setattr(page_export.os, "fsync", fail_sync)
    monkeypatch.setattr(page_export.os, "rename", fail_rename)
    monkeypatch.setattr(page_export, "encode", fail_encode)
    with pytest.raises(OSError, match="simulated interruption"):
        page_export.export_run(run.name, output_dir="export")
    assert not list(Path("export").iterdir())


@pytest.mark.parametrize("committed", [False, True])
def test_directory_sync_failure_preserves_the_publication_boundary(monkeypatch, tmp_path, committed):
    run = saved({"records": [{"id": "preserved"}]})
    target = tmp_path / "export"
    sync_directory = page_export._sync_directory

    def fail_sync(directory):
        if (directory == target) == committed:
            raise OSError("sync failed")
        sync_directory(directory)

    monkeypatch.setattr(page_export, "_sync_directory", fail_sync)
    with pytest.raises(OSError, match="Export published at" if committed else "sync failed") as exc:
        page_export.export_run(run.name, output_dir=str(target))
    if committed:
        (folder,) = target.iterdir()
        assert str(folder) in str(exc.value)
        assert {f.suffix for f in folder.iterdir()} == {".json", ".csv"}
    else:
        assert not list(target.iterdir())


async def test_simultaneous_readers_publish_distinct_complete_pairs():
    run = saved({"records": [{"n": i} for i in range(30)]})
    jobs = [read_result(run.name, "records", output_dir="export", out_prefix="same") for _ in range(16)]
    results = await asyncio.gather(*jobs)
    for result in results:
        data, rows = read_pair(result["exported"])
        assert [int(row["n"]) for row in rows] == [r["n"] for r in data["records"]]
    assert len(list(Path("export").iterdir())) == len(results)
    assert len({result["exported"]["export_dir"] for result in results}) == len(results)


async def test_legacy_run_without_embedded_id_still_exports():
    run = saved({"records": [{"id": "legacy"}]})
    index = store.load_index(run)
    del index["run_id"]
    (run / "index.json").write_text(json.dumps(index))
    result = await read_result(run.name, output_dir="export")
    content, rows = read_pair(result["exported"])
    assert content["run_id"] == run.name and rows[0]["id"] == "legacy"


@pytest.mark.parametrize("when", ["before", "after"])
def test_abrupt_exit_at_first_publication_is_all_or_nothing(tmp_path, when):
    """Exit without unwinding, exactly at the first change to a public path."""
    run = saved({"records": [{"id": "SKU-1", "price": "12.00"}]})
    target = tmp_path / "exports"
    child = """
import os, sys
from pathlib import Path
from magic_scraper import keychain_results as store, page_export

root, run_id, target, when = sys.argv[1:]
store.ROOT = Path(root)
def interrupt(operation):
    def move(src, dst, *args, **kwargs):
        publish = Path(dst).parent == Path(target) and not Path(dst).name.startswith(".")
        if publish and when == "before":
            os._exit(76)
        result = operation(src, dst, *args, **kwargs)
        if publish:
            os._exit(76)
        return result
    return move

os.rename = interrupt(os.rename)
os.replace = interrupt(os.replace)
page_export.export_run(run_id, output_dir=target)
"""
    env = dict(os.environ, PYTHONPATH=str(Path(page_export.__file__).resolve().parents[1]))
    proc = subprocess.run(
        [sys.executable, "-c", child, str(store.ROOT), run.name, str(target), when],
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 76
    published = [p for p in target.iterdir() if not p.name.startswith(".")]
    if when == "before":
        assert published == []
    else:
        (folder,) = published
        assert folder.is_dir() and len(list(folder.iterdir())) == 2
        (document,) = folder.glob("*.json")
        (table,) = folder.glob("*.csv")
        assert json.loads(document.read_text())["records"] == [{"id": "SKU-1", "price": "12.00"}]
        with table.open(newline="") as stream:
            (row,) = csv.DictReader(stream)
        assert row["id"] == "SKU-1" and row["price"] == "12.00"
    # Neither kind of interruption should block a new export.
    data, rows = read_pair(page_export.export_run(run.name, output_dir=str(target)))
    assert len(data["records"]) == len(rows) == 1


@pytest.mark.parametrize(
    "strict",
    [False, None, [], "yes", {"accepted": True, "released_rows": 0}, {"accepted": True, "released_rows": 2}],
)
def test_malformed_strict_receipt_cannot_authorize_export(strict):
    run = saved({"records": [{"id": 1}]}, strict=strict)
    with pytest.raises(ValueError):
        page_export.export_run(run.name, output_dir="export")
    assert not Path("export").exists()


def test_no_output_through_symlinked_parent(tmp_path):
    run = saved({"records": [{"id": 1}]})
    target = tmp_path / "destination"
    target.mkdir()
    try:
        Path("link").symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks unavailable")
    with pytest.raises(ValueError):
        page_export.export_run(run.name, output_dir="link/child")
    assert not list(target.iterdir())


async def test_cancel_before_publication_removes_staged_pair(monkeypatch):
    run = saved({"records": [{"id": 1}]})
    started, release, finished = Event(), Event(), Event()
    write_pair = page_export._write_pair
    export = page_export.export_run

    def delay(*args):
        result = write_pair(*args)
        started.set()
        assert release.wait(10)
        return result

    def observe(*args, **kwargs):
        try:
            return export(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(page_export, "_write_pair", delay)
    monkeypatch.setattr(page_export, "export_run", observe)
    pending = asyncio.create_task(read_result(run.name, output_dir="export"))
    try:
        assert await asyncio.to_thread(started.wait, 10)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    finally:
        release.set()
    assert await asyncio.to_thread(finished.wait, 10)
    assert not list(Path("export").iterdir())
