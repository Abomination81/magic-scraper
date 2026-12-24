import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest
from filelock import FileLock

from magic_scraper.binary_archive import BinaryArchive
from magic_scraper.documents import PDFRequest, extract_documents
from magic_scraper.file_batch import download_batch
from magic_scraper.reconcile import ReconcileRequest, reconcile
from test_file_batch import attachment_site as attachment_site
from test_file_batch import manifest, options, rows

mupdf = pytest.importorskip("pymupdf")
pytest.importorskip("reportlab")
from pdf_fixture import mixed_pdf  # noqa: E402


@pytest.fixture
def mixed(tmp_path):
    if not shutil.which("pdftoppm") or not shutil.which("tesseract"):
        pytest.skip("Mixed PDF trial needs Poppler and Tesseract")
    return mixed_pdf(tmp_path / "fixture").read_bytes()


def native(pages=2, encrypted=False):
    with mupdf.open() as doc:
        for n in range(pages):
            page = doc.new_page()
            page.insert_text(
                (40, 50),
                f"Page {n + 1}: Complete native text with enough characters to skip optical recognition.",
            )
        if encrypted:
            return doc.tobytes(encryption=mupdf.PDF_ENCRYPT_AES_256, user_pw="fixture-password")
        return doc.tobytes()


async def acquire(site, path, data=None, name="document.pdf", alias=None):
    base, state = site
    state["data"][1] = native() if data is None else data
    state["data"][2] = b"notes\n"
    items = [
        {
            "url": base + "/file/1",
            "name": name,
            "expected_sha256": hashlib.sha256(state["data"][1]).hexdigest(),
            "provenance": {"record": 1},
        },
        {
            "url": base + "/file/1",
            "name": alias or name,
            "expected_sha256": hashlib.sha256(state["data"][1]).hexdigest(),
            "provenance": {"record": 2},
        },
        {"url": base + "/file/2", "name": "notes.txt"},
    ]
    source = path / "source"
    assert (await download_batch(manifest(path / "manifest.jsonl", items), source, options()))["accepted"]
    return source


def request(source, **kwargs):
    return PDFRequest(source_dir=str(source), **kwargs)


def binary(ref, out):
    ref = ref["$binary"]
    with (out / "blobs.bin").open("rb") as stream:
        stream.seek(ref["offset"])
        value = stream.read(ref["bytes"])
    assert hashlib.sha256(value).hexdigest() == ref["sha256"]
    return value


async def test_mixed_pages_resume_and_preserve_all_evidence(attachment_site, tmp_path, mixed):
    source = await acquire(attachment_site, tmp_path, mixed)
    out = tmp_path / "documents"
    first = extract_documents(request(source, max_units_per_run=2), out)
    assert not first["accepted"] and first["records"] == 2
    final = extract_documents(request(source), out)
    assert final["accepted"] and final["records"] == 4, final
    records = rows(out / "records.jsonl")
    assert [r["_source"]["kind"] for r in records] == ["embedded_file", "page", "page", "page"]
    assert binary(records[0]["record"]["payload"], out) == b'{"company":"Alpha","count":10}\n'
    pages = [r["record"] for r in records[1:]]
    assert [[c["text"] for c in r] for r in pages[0]["tables"][0]["cells"]] == [
        ["Name", "Value", "Value"],
        ["Alpha", "10", "20"],
        ["Beta", "30", "40"],
    ]
    # Same-name widgets share the PDF's logical value; the second appearance still renders B200.
    assert [p["form_fields"][0]["value"] for p in (pages[0], pages[2])] == ["A100", "A100"]
    assert "B200" in pages[2]["native_text"]
    assert all(p["form_fields"][0]["name"] == "account" for p in (pages[0], pages[2]))
    assert "SCANNED INVENTORY Item Count Delta 42 Epsilon 73" in pages[1]["text"]
    assert "Hidden scan total 8642" in pages[2]["text"] and pages[2]["rotation"] == 90
    assert "Hidden" not in pages[2]["native_text"] and pages[2]["ocr"]["state"] == "performed"
    attachment = next(a for a in pages[0]["annotations"] if "payload" in a)
    assert binary(attachment["payload"], out) == b"item,count\nAlpha,10\n"
    assert len(rows(out / "associations.jsonl")) == 3
    links = rows(out / "links.jsonl")
    assert links[0]["link"]["uri"] == "https://example.test/moved-data?format=json"
    assert links[0]["state"] == "declared_not_followed"
    assert not (tmp_path / "details.json").exists()
    before = (out / "records.jsonl").read_bytes()
    assert extract_documents(request(source), out)["units_added_this_run"] == 0
    assert (out / "records.jsonl").read_bytes() == before


@pytest.mark.parametrize(
    "target", ["record", "inventory", "roster", "seal", "pack", "source_bytes", "reference"]
)
async def test_rejects_corruption(attachment_site, tmp_path, target):
    source = await acquire(attachment_site, tmp_path)
    out = tmp_path / "documents"
    assert extract_documents(request(source), out)["accepted"]
    if target == "pack":
        with (out / "blobs.bin").open("r+b") as stream:
            stream.write(b"BAD!")
    elif target == "source_bytes":
        file = next(r["file"] for r in rows(source / "files.jsonl") if r["item"]["name"].endswith("pdf"))
        with Path(file).open("r+b") as stream:
            stream.write(b"BAD!")
    else:
        with sqlite3.connect(out / "documents.sqlite3") as db:
            if target == "reference":
                from magic_scraper.batch_spec import digest
                from magic_scraper.dataset_source import bounded_json

                row = json.loads(db.execute("SELECT body FROM units WHERE number=0").fetchone()[0])
                row["record"]["preview"]["$binary"]["offset"] += 1
                raw = bounded_json(row, 5_000_000)
                db.execute(
                    "UPDATE units SET body=?,hash=?,bytes=? WHERE number=0",
                    (raw, digest(raw), len(raw.encode()) + 1),
                )
            else:
                db.execute(
                    {
                        "record": "UPDATE units SET body='{}' WHERE number=0",
                        "inventory": "UPDATE sources SET inventory='{}' WHERE state='ready'",
                        "roster": "DELETE FROM units WHERE number=0",
                        "seal": "UPDATE sources SET seal='bad'",
                    }[target]
                )
    with pytest.raises((ValueError, KeyError)):
        extract_documents(request(source), out)


@pytest.mark.parametrize(
    "limit,value",
    [
        ("max_render_pixels", 100),
        ("max_blob_bytes", 1),
        ("max_output_bytes", 100),
        ("max_record_bytes", 128),
        ("max_units", 1),
    ],
)
async def test_bounds_and_explicit_retry(attachment_site, tmp_path, limit, value):
    source = await acquire(attachment_site, tmp_path)
    out = tmp_path / "documents"
    first = extract_documents(request(source, **{limit: value}), out)
    assert not first["accepted"]
    assert not extract_documents(request(source), out)["accepted"]
    assert extract_documents(request(source, retry_failed=True), out)["accepted"]


@pytest.mark.parametrize(
    "data,error", [(b"%PDFgarbage", "FileDataError"), (native(encrypted=True), "password_required")]
)
async def test_unreadable_pdf_is_explicit(attachment_site, tmp_path, data, error):
    source = await acquire(attachment_site, tmp_path, data)
    out = tmp_path / "documents"
    result = extract_documents(request(source), out)
    assert not result["accepted"] and result["source_states"]["failed"] == 1
    assert error in next(r["error"] for r in rows(out / "sources.jsonl") if r["state"] == "failed")


async def test_ocr_disabled_is_reviewable(attachment_site, tmp_path, mixed):
    source = await acquire(attachment_site, tmp_path, mixed)
    out = tmp_path / "documents"
    result = extract_documents(request(source, ocr="never"), out)
    assert not result["accepted"] and result["unit_states"]["review"] == 2
    assert "ocr_not_performed_for_flagged_page" in rows(out / "records.jsonl")[2]["record"]["issues"]


async def test_worker_timeout_can_be_retried(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path)
    out = tmp_path / "documents"
    assert not extract_documents(request(source, worker_timeout=0.1), out)["accepted"]
    assert extract_documents(request(source, retry_failed=True), out)["accepted"]


async def test_run_deadline_keeps_work_pending_for_ordinary_resume(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path)
    out = tmp_path / "documents"
    first = extract_documents(request(source, max_seconds=.01), out)
    assert not first["accepted"] and first["reason"] == "run_time_budget_exhausted"
    assert "failed" not in first["source_states"] and "failed" not in first["unit_states"]
    assert extract_documents(request(source), out)["accepted"]


async def test_finished_worker_is_not_signalled_after_reaping(attachment_site, tmp_path, monkeypatch):
    source = await acquire(attachment_site, tmp_path)

    def forbidden(*args):
        raise PermissionError("A finished worker no longer owns its process-group ID")

    monkeypatch.setattr("magic_scraper.documents.os.killpg", forbidden)
    assert extract_documents(request(source), tmp_path / "documents")["accepted"]


async def test_partial_documents_reconciliation_and_binary_verification(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path)
    out = tmp_path / "documents"
    extract_documents(request(source, max_units_per_run=1), out)
    spec = ReconcileRequest(reference={"path": str(out)}, candidate={"path": str(out)})
    assert not reconcile(spec, tmp_path / "partial")["accepted"]
    assert extract_documents(request(source), out)["accepted"]
    assert reconcile(spec, tmp_path / "complete")["accepted"]
    with (out / "blobs.bin").open("r+b") as stream:
        stream.write(b"BAD!")
    result = reconcile(spec, tmp_path / "damaged")
    assert not result["accepted"] and "binary" in result["reason"]


async def test_missing_ocr_retains_native_evidence(attachment_site, tmp_path, mixed, monkeypatch):
    source = await acquire(attachment_site, tmp_path, mixed)
    out = tmp_path / "documents"
    with monkeypatch.context() as scoped:
        scoped.setenv("PATH", str(tmp_path / "no-executables"))
        result = extract_documents(request(source), out)
    assert not result["accepted"] and result["unit_states"]["review"] == 2
    assert "Native text" in rows(out / "records.jsonl")[1]["record"]["native_text"]
    with pytest.raises(ValueError, match="model weights/versions changed"):
        extract_documents(request(source, retry_failed=True), out)


async def test_binary_transaction_rolls_back_and_uncommitted_tail_is_removed(
    attachment_site, tmp_path, monkeypatch
):
    source = await acquire(attachment_site, tmp_path)
    out = tmp_path / "documents"
    original = BinaryArchive.flush

    def fail(self):
        original(self)
        raise RuntimeError("injected after binary fsync")

    with monkeypatch.context() as scoped:
        scoped.setattr(BinaryArchive, "flush", fail)
        with pytest.raises(RuntimeError, match="injected"):
            extract_documents(request(source), out)
    with sqlite3.connect(out / "documents.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM units WHERE body IS NOT NULL").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM blobs").fetchone()[0] == 0
    with (out / "blobs.bin").open("ab") as stream:
        stream.write(b"uncommitted")
    assert extract_documents(request(source), out)["accepted"]


async def test_alias_selection_lock_and_contract_change(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path, name="download", alias="data.pdf")
    out = tmp_path / "documents"
    with FileLock(source / "files.lock"):
        assert extract_documents(request(source), out)["status"] == "busy"
    assert extract_documents(request(source, include=["*.pdf"]), out)["accepted"]
    with pytest.raises(ValueError, match="contract changed"):
        extract_documents(request(source, include=["*"], ocr="never"), out)
    with pytest.raises(ValueError, match="No selected PDF"):
        extract_documents(request(source, include=["*.txt"]), tmp_path / "none")


async def test_killed_cli_resumes_committed_pages(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path, native(8))
    out, spec = tmp_path / "documents", tmp_path / "spec.json"
    spec.write_text(request(source).model_dump_json())
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "from magic_scraper.cli import main; main()",
        "extract-documents",
        "--spec",
        str(spec),
        "--out",
        str(out),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        for _ in range(1500):
            if (out / "documents.sqlite3").exists():
                try:
                    with sqlite3.connect(out / "documents.sqlite3") as db:
                        if db.execute("SELECT count(*) FROM units WHERE body IS NOT NULL").fetchone()[0] >= 1:
                            proc.kill()
                            break
                except sqlite3.OperationalError:
                    pass
            if proc.returncode is not None:
                pytest.fail("CLI exited before interruption")
            await asyncio.sleep(0.01)
        else:
            pytest.fail("No committed PDF page")
        await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.communicate()
    final = extract_documents(request(source), out)
    assert final["accepted"] and final["records"] == 8
    assert [r["record"]["number"] for r in rows(out / "records.jsonl")] == list(range(1, 9))


async def test_real_docling_scanned_cell_geometry(attachment_site, tmp_path, mixed):
    models = os.environ.get("MAGIC_TEST_DOCLING_MODELS")
    if not models:
        pytest.skip("Opt-in local Docling model cache")
    source = await acquire(attachment_site, tmp_path, mixed)
    out = tmp_path / "documents"
    result = extract_documents(request(source, docling_models_dir=models), out)
    assert result["accepted"], result
    page = rows(out / "records.jsonl")[2]["record"]
    cells = page["layout"]["tables"][0]["table_cells"]
    assert [c["text"] for c in cells] == ["Item", "Count", "Delta", "42", "Epsilon", "73"]
    assert all(c["bbox"] and c["row_span"] == c["col_span"] == 1 for c in cells)
