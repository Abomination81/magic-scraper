"""Optional stored previews preserve extraction while avoiding unnecessary rasterization."""

import json
import os
from pathlib import Path

import pytest
import pymupdf

from magic_scraper.pdf_spec import PDFRequest
from magic_scraper.pdf_worker import Worker
from magic_scraper.documents import PDFJob, extract_documents
from test_documents import acquire, native
from test_documents import mixed as mixed
from test_file_batch import attachment_site as attachment_site
from test_file_batch import rows


def worker(tmp_path, **kwargs):
    tmp_path.mkdir()
    return Worker(PDFRequest(source_dir="/owned/source", tables="off", **kwargs).model_dump(), tmp_path)


def test_default_policy_keeps_original_serialization_and_identity():
    baseline = json.loads((Path(__file__).parent / "fixtures/pdf-default-policy-a58.json").read_text())
    request = PDFRequest(source_dir="/owned/source")
    assert request.model_dump() == baseline["dump"]
    assert request.identity() == baseline["identity"]
    assert PDFRequest(source_dir="/owned/source", retain_previews=True).identity() == baseline["identity"]
    assert "retain_previews" not in request.model_dump()


def test_disabled_previews_are_a_distinct_generation():
    request = PDFRequest(source_dir="/owned/source", retain_previews=False)
    assert request.model_dump()["retain_previews"] is False
    assert request.identity() != PDFRequest(source_dir="/owned/source").identity()


def test_native_extraction_is_equal_without_any_rasterization(tmp_path, monkeypatch):
    with pymupdf.open(stream=native(1), filetype="pdf") as doc:
        previous = worker(tmp_path / "default", ocr="never").page(doc, 0)
        assert "preview" in previous

        def forbidden(*args, **kwargs):
            pytest.fail("Clean native extraction must not render without stored previews")

        monkeypatch.setattr(pymupdf.Page, "get_pixmap", forbidden)
        current = worker(tmp_path / "no-preview", ocr="never", retain_previews=False, max_render_pixels=100)
        result = current.page(doc, 0)
        assert "preview" not in result
        assert result == {k: v for k, v in previous.items() if k != "preview"}
        assert current.payloads == []


@pytest.mark.parametrize("ocr", ["auto", "always"])
def test_scanned_page_still_renders_for_actual_ocr(tmp_path, monkeypatch, mixed, ocr):
    calls = []
    original = pymupdf.Page.get_pixmap

    def observe(page, *args, **kwargs):
        calls.append(page.number)
        return original(page, *args, **kwargs)

    monkeypatch.setattr(pymupdf.Page, "get_pixmap", observe)
    with pymupdf.open(stream=mixed, filetype="pdf") as doc:
        current = worker(tmp_path / "scan", ocr=ocr, retain_previews=False)
        result = current.page(doc, 1)
        assert calls == [1]
        assert result["ocr"]["state"] == "performed"
        assert {"SCANNED", "INVENTORY", "Delta", "42", "Epsilon", "73"} <= {
            word["text"] for word in result["ocr_words"]
        }
        assert "preview" not in result
        assert not any(payload["kind"] == "page_preview" for payload in current.payloads)
        assert any(payload["kind"] == "page_image" for payload in current.payloads)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"ocr": "always", "tables": "off"},
        {"ocr": "never", "tables": "layout"},
        {"ocr": "never", "tables": "lines", "docling_models_dir": "/unused/pixel-guard"},
    ],
)
def test_required_processing_keeps_render_pixel_guard(tmp_path, monkeypatch, kwargs):
    def forbidden(*args, **kwargs):
        pytest.fail("Pixel bound must fail before raster allocation")

    monkeypatch.setattr(pymupdf.Page, "get_pixmap", forbidden)
    folder = tmp_path / "guard"
    folder.mkdir()
    current = Worker(
        PDFRequest(
            source_dir="/owned/source", retain_previews=False, max_render_pixels=100, **kwargs
        ).model_dump(),
        folder,
    )
    with pymupdf.open(stream=native(1), filetype="pdf") as doc:
        with pytest.raises(ValueError, match="max_render_pixels"):
            current.page(doc, 0)


def test_ocr_failure_retains_scan_evidence_without_preview(tmp_path, monkeypatch, mixed):
    def fail(*args, **kwargs):
        raise ValueError("owned OCR failure")

    monkeypatch.setattr(Worker, "ocr", fail)
    with pymupdf.open(stream=mixed, filetype="pdf") as doc:
        current = worker(tmp_path / "failed", retain_previews=False)
        result = current.page(doc, 1)
        assert result["ocr"]["state"] == "failed" and result["issues"] == ["ocr_failed:owned OCR failure"]
        assert "preview" not in result and result["images"]
        assert any(payload["kind"] == "page_image" for payload in current.payloads)


async def test_durable_extractor_replays_preview_free_pages(attachment_site, tmp_path, monkeypatch):
    source = await acquire(attachment_site, tmp_path)
    request = PDFRequest(source_dir=str(source), retain_previews=False, ocr="never", tables="off")
    output = tmp_path / "documents"
    first = extract_documents(request, output)
    assert first["accepted"] and first["binary_bytes"] == 0
    records = rows(output / "records.jsonl")
    assert len(records) == 2 and all("preview" not in row["record"] for row in records)
    before = (output / "records.jsonl").read_bytes()

    def forbidden(*args, **kwargs):
        pytest.fail("Completed extraction reuse must not start a worker")

    monkeypatch.setattr(PDFJob, "worker", forbidden)
    replay = extract_documents(request, output)
    assert replay["accepted"] and replay["units_added_this_run"] == 0
    assert (output / "records.jsonl").read_bytes() == before


async def test_preview_policy_cannot_replace_existing_generation(attachment_site, tmp_path):
    source = await acquire(attachment_site, tmp_path)
    output = tmp_path / "documents"
    assert extract_documents(PDFRequest(source_dir=str(source), ocr="never", tables="off"), output)[
        "accepted"
    ]
    with pytest.raises(ValueError):
        extract_documents(
            PDFRequest(source_dir=str(source), ocr="never", tables="off", retain_previews=False), output
        )


def test_real_scanned_table_layout_survives_without_stored_preview(tmp_path, mixed):
    models = os.environ.get("MAGIC_TEST_DOCLING_MODELS")
    if not models:
        pytest.skip("Opt-in local Docling model cache")
    folder = tmp_path / "layout"
    folder.mkdir()
    current = Worker(
        PDFRequest(source_dir="/owned/source", retain_previews=False, docling_models_dir=models).model_dump(),
        folder,
    )
    with pymupdf.open(stream=mixed, filetype="pdf") as doc:
        result = current.page(doc, 1)
    assert "preview" not in result and result["layout"]
    assert not result["issues"]
    cells = result["layout"]["tables"][0]["table_cells"]
    assert [cell["text"] for cell in cells] == ["Item", "Count", "Delta", "42", "Epsilon", "73"]
    assert all(cell["bbox"] for cell in cells)
    assert not any(payload["kind"] == "page_preview" for payload in current.payloads)
