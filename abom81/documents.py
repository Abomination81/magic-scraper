"""
Document extraction — fast, tiered PDF / image → structured data.
================================================================
Built for the real bottleneck: government forms (Secretary-of-State filings,
permits, licenses) that only exist as PDFs or scanned images. Extracting their
data by hand is the slow part; this makes it a function call.

Tiered, fastest-first — each tier only runs if the cheaper one comes up empty:

  1. AcroForm fields   — fillable-PDF form widgets → {field: value}   (instant, exact)
  2. Native text+tables— pymupdf text + pdfplumber tables            (instant, for digital PDFs)
  3. OCR               — rapidocr (ONNX, CPU, no torch) on rendered   (for SCANNED PDFs / JPGs)
                         pages / images
  4. Key-value mining  — label:value pairs from text layout           (for non-AcroForm forms)

Deterministic. No LLM. `docling`/VLM can be slotted as a heavy high-accuracy
escalation later, but this tier covers the vast majority of gov forms fast.
"""

from __future__ import annotations

import io
import re
from pathlib import Path


def extract_document(source, ocr: str = "auto", max_pages: int = 0) -> dict:
    """
    Extract text, tables, and form fields from a PDF or image.

    Args:
        source:    path to a .pdf / .png / .jpg / .jpeg / .tiff (or raw bytes for images)
        ocr:       "auto" (OCR only if no text layer) | "always" | "never"
        max_pages: cap pages processed (0 = all)

    Returns:
        { type, pages, method, form_fields, text, tables, key_values, ocr_used, notes }
    """
    if isinstance(source, (bytes, bytearray)):
        return _extract_image_bytes(bytes(source), ocr_force=(ocr != "never"))

    path = Path(source)
    ext = path.suffix.lower()
    if ext in (".png", ".jpg", ".jpeg", ".tiff", ".bmp", ".webp"):
        return _extract_image(path, ocr_force=(ocr != "never"))
    if ext == ".pdf":
        return _extract_pdf(path, ocr=ocr, max_pages=max_pages)
    return {"type": "unknown", "notes": [f"unsupported extension: {ext}"]}


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------
def _extract_pdf(path: Path, ocr: str, max_pages: int) -> dict:
    import fitz  # PyMuPDF

    result = {
        "type": "pdf", "method": [], "pages": 0, "form_fields": {},
        "text": "", "tables": [], "key_values": {}, "ocr_used": False, "notes": [],
    }
    doc = fitz.open(str(path))
    n = doc.page_count
    result["pages"] = n
    limit = min(n, max_pages) if max_pages else n

    # --- Tier 1: AcroForm fillable fields (exact, instant) ---
    fields = {}
    for i in range(limit):
        page = doc[i]
        for w in (page.widgets() or []):
            name = (w.field_name or "").strip()
            val = w.field_value
            if name and val not in (None, ""):
                fields[name] = val
    if fields:
        result["form_fields"] = fields
        result["method"].append("acroform")

    # --- Tier 2: native text ---
    texts = []
    for i in range(limit):
        texts.append(doc[i].get_text("text"))
    full_text = "\n".join(texts).strip()
    has_text_layer = len(full_text) > 40

    # --- Tier 3: OCR if scanned (no/low text) ---
    if (ocr == "always") or (ocr == "auto" and not has_text_layer):
        ocr_text = _ocr_pdf_pages(doc, limit)
        if ocr_text:
            full_text = (full_text + "\n" + ocr_text).strip() if full_text else ocr_text
            result["ocr_used"] = True
            result["method"].append("ocr")
    if has_text_layer:
        result["method"].append("native_text")

    result["text"] = full_text[:200_000]
    doc.close()

    # --- Tables: pymupdf find_tables() (35-95x faster than pdfplumber) ---
    if has_text_layer:
        result["tables"] = _pdf_tables_fast(str(path), limit)
        if result["tables"]:
            result["method"].append("tables_fast")
        elif fields is None:  # only fall back to slow pdfplumber if fast found nothing
            slow = _pdf_tables(path, limit)
            if slow:
                result["tables"] = slow
                result["method"].append("tables_pdfplumber")

    # --- Tier 4: key-value mining (for forms without AcroForm) ---
    if not fields:
        result["key_values"] = _mine_key_values(full_text)
        if result["key_values"]:
            result["method"].append("key_value")

    return result


def _pdf_tables_fast(path: str, limit: int) -> list:
    """PyMuPDF native table detection — 35-95x faster than pdfplumber."""
    import fitz
    tables = []
    try:
        doc = fitz.open(path)
        for i in range(min(doc.page_count, limit)):
            try:
                found = doc[i].find_tables()
            except Exception:
                continue
            for t in (found.tables if hasattr(found, "tables") else []):
                data = t.extract()
                rows = [[(c or "").strip() for c in row] for row in data if any(row)]
                if len(rows) >= 2:
                    headers = rows[0]
                    recs = [dict(zip(headers, r)) for r in rows[1:] if len(r) == len(headers)]
                    tables.append({"page": i + 1, "headers": headers,
                                   "rows": recs or rows[1:], "n_rows": len(rows) - 1})
        doc.close()
    except Exception:
        pass
    return tables


def _pdf_tables(path: Path, limit: int) -> list:
    try:
        import pdfplumber
    except Exception:
        return []
    tables = []
    try:
        with pdfplumber.open(str(path)) as pdf:
            for i, page in enumerate(pdf.pages[:limit]):
                for t in (page.extract_tables() or []):
                    rows = [[(c or "").strip() for c in row] for row in t if any(row)]
                    if len(rows) >= 2:
                        headers = rows[0]
                        recs = []
                        for r in rows[1:]:
                            if len(r) == len(headers):
                                recs.append(dict(zip(headers, r)))
                        tables.append({"page": i + 1, "headers": headers,
                                       "rows": recs or rows[1:], "n_rows": len(rows) - 1})
    except Exception:
        pass
    return tables


def _ocr_pdf_pages(doc, limit: int) -> str:
    """Render pages to images and OCR (for scanned PDFs)."""
    engine = _ocr_engine()
    if not engine:
        return ""
    import fitz
    import numpy as np
    out = []
    for i in range(limit):
        pix = doc[i].get_pixmap(matrix=fitz.Matrix(2, 2))  # 2x = ~144dpi
        img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
        if pix.n == 4:
            img = img[:, :, :3]
        res, _ = engine(img)
        if res:
            out.append("\n".join(line[1] for line in res))
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------
def _extract_image(path: Path, ocr_force: bool) -> dict:
    return _extract_image_bytes(path.read_bytes(), ocr_force, name=path.name)


def _extract_image_bytes(data: bytes, ocr_force: bool, name: str = "image") -> dict:
    result = {"type": "image", "method": [], "text": "", "tables": [],
              "key_values": {}, "ocr_used": False, "notes": []}
    if not ocr_force:
        return result
    engine = _ocr_engine()
    if not engine:
        result["notes"].append("rapidocr not installed")
        return result
    try:
        import numpy as np
        from PIL import Image
        img = np.array(Image.open(io.BytesIO(data)).convert("RGB"))
        res, _ = engine(img)
        text = "\n".join(line[1] for line in res) if res else ""
        result["text"] = text
        result["ocr_used"] = True
        result["method"].append("ocr")
        result["key_values"] = _mine_key_values(text)
    except Exception as e:
        result["notes"].append(f"OCR failed: {type(e).__name__}: {e}")
    return result


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
_OCR_SINGLETON = None
_OCR_TRIED = False


def _ocr_engine():
    global _OCR_SINGLETON, _OCR_TRIED
    if _OCR_TRIED:
        return _OCR_SINGLETON
    _OCR_TRIED = True
    try:
        from rapidocr_onnxruntime import RapidOCR
        _OCR_SINGLETON = RapidOCR()
    except Exception:
        _OCR_SINGLETON = None
    return _OCR_SINGLETON


_KV_RE = re.compile(r"^\s*([A-Z][A-Za-z0-9 /()&.'\-]{2,45}?)\s*[:\-]\s*(.+?)\s*$")


def _mine_key_values(text: str) -> dict:
    """Extract 'Label: value' pairs common in forms."""
    kv = {}
    for line in text.splitlines():
        m = _KV_RE.match(line)
        if m:
            label, val = m.group(1).strip(), m.group(2).strip()
            if 1 <= len(val) <= 200 and not val.isdigit() or len(val) <= 60:
                if label not in kv:
                    kv[label] = val
    return kv


# ---------------------------------------------------------------------------
# Scale: parallel batch processing (for 50k+ pages/documents)
# ---------------------------------------------------------------------------
def _worker_init():
    """Cap per-process OCR threads so N processes don't oversubscribe cores."""
    import os
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    os.environ.setdefault("ORT_NUM_THREADS", "1")


def _worker_extract(args):
    path, ocr, max_pages = args
    try:
        r = extract_document(path, ocr=ocr, max_pages=max_pages)
        r["path"] = str(path)
        return r
    except Exception as e:
        return {"path": str(path), "error": f"{type(e).__name__}: {e}"}


def process_batch(paths: list, workers: int = 0, ocr: str = "auto",
                  max_pages: int = 0) -> dict:
    """
    Extract many documents in PARALLEL across CPU cores — for 50k-page workloads.

    Strategy (from the scale research): text-layer routing means most digital
    PDFs skip OCR entirely (pymupdf get_text, ~180 pages/s); only scanned pages
    hit rapidocr, spread one-engine-per-process across cores. `workers=0` uses
    (physical cores - 1).

    Returns { results, n, n_ok, elapsed_sec, pages_total }.
    """
    import os
    import time
    from concurrent.futures import ProcessPoolExecutor

    workers = workers or max(1, (os.cpu_count() or 2) - 1)
    args = [(p, ocr, max_pages) for p in paths]
    started = time.time()
    results = []
    with ProcessPoolExecutor(max_workers=workers, initializer=_worker_init) as ex:
        for r in ex.map(_worker_extract, args):
            results.append(r)
    elapsed = round(time.time() - started, 2)
    pages = sum(r.get("pages", 0) for r in results)
    ok = sum(1 for r in results if "error" not in r)
    return {"results": results, "n": len(paths), "n_ok": ok,
            "workers": workers, "elapsed_sec": elapsed, "pages_total": pages,
            "pages_per_sec": round(pages / elapsed, 1) if elapsed else None}


def available() -> dict:
    """Report which document backends are installed."""
    out = {}
    for mod, key in [("fitz", "pymupdf"), ("pdfplumber", "pdfplumber"),
                     ("rapidocr_onnxruntime", "rapidocr"), ("docling", "docling")]:
        try:
            __import__(mod)
            out[key] = True
        except Exception:
            out[key] = False
    return out
