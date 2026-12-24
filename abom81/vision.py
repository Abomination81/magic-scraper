"""
Screenshot → structured data via OCR (selectorless).
===================================================================
When a site renders its data to canvas/images, hides it in shadow DOM, or is
otherwise JS-heavy, you render the page and read pixels. Two tiers:

  1. Deterministic (default, CPU, no heavy deps): OCR the screenshot with
     rapidocr, then reconstruct a TABLE from the text bounding boxes by
     clustering into rows (y) and columns (x). No model download.
  2. VLM escalation (optional): hand the image to a local vision-language model
     (dots.ocr ~1.7B or Qwen2.5-VL-3B) for messy/merged-cell tables. Wired behind
     one interface; only loads if the package + model are present.

Deterministic tier is always available. Stays AI-agnostic by default.
"""

from __future__ import annotations

import io
import os


def screenshot_to_table(source, engine: str = "auto") -> dict:
    """
    Extract a table (list of row-dicts) from a screenshot of tabular data.

    Args:
        source: path or bytes of a PNG/JPG screenshot
        engine: "auto" (deterministic OCR clustering) | "vlm" (force VLM if installed)

    Returns { rows, headers, n_rows, method, confidence }.
    """
    from abom81 import errors
    try:
        data = _load_bytes(source)
    except Exception as e:
        return errors.from_exception(e, note="could not read screenshot source")
    if engine == "vlm":
        vlm = _vlm_extract(data)
        if vlm is not None:
            return vlm
        # fall through to deterministic if VLM unavailable
    return _ocr_table(data)


# ---------------------------------------------------------------------------
# Deterministic: OCR → row/column clustering
# ---------------------------------------------------------------------------
def _ocr_table(data: bytes) -> dict:
    from abom81 import errors
    engine = _ocr_engine()
    if not engine:
        return errors.error("dependency", "rapidocr not installed — "
                            "pip install rapidocr_onnxruntime", method="none")
    import numpy as np
    from PIL import Image

    img = np.array(Image.open(io.BytesIO(data)).convert("RGB"))
    result, _ = engine(img)
    if not result:
        return {"rows": [], "headers": [], "n_rows": 0, "method": "ocr", "confidence": 0.0}

    # each item: [box(4 pts), text, score]
    cells = []
    for box, text, score in result:
        ys = [p[1] for p in box]
        xs = [p[0] for p in box]
        cells.append({"text": (text or "").strip(),
                      "cy": sum(ys) / 4, "cx": sum(xs) / 4,
                      "x0": min(xs), "y0": min(ys), "h": max(ys) - min(ys)})
    cells = [c for c in cells if c["text"]]
    if not cells:
        return {"rows": [], "headers": [], "n_rows": 0, "method": "ocr", "confidence": 0.0}

    # --- cluster into rows by vertical proximity ---
    cells.sort(key=lambda c: c["cy"])
    med_h = sorted(c["h"] for c in cells)[len(cells) // 2] or 12
    row_tol = med_h * 0.7
    rows_raw = []
    cur = [cells[0]]
    for c in cells[1:]:
        if abs(c["cy"] - cur[-1]["cy"]) <= row_tol:
            cur.append(c)
        else:
            rows_raw.append(cur)
            cur = [c]
    rows_raw.append(cur)

    # --- infer column x-centers from the widest row ---
    anchor = max(rows_raw, key=len)
    col_centers = sorted(c["cx"] for c in sorted(anchor, key=lambda c: c["cx"]))

    def to_cols(row):
        row = sorted(row, key=lambda c: c["cx"])
        out = [""] * len(col_centers)
        for c in row:
            # nearest column center
            j = min(range(len(col_centers)), key=lambda k: abs(col_centers[k] - c["cx"]))
            out[j] = (out[j] + " " + c["text"]).strip() if out[j] else c["text"]
        return out

    grid = [to_cols(r) for r in rows_raw]
    grid = [r for r in grid if any(r)]
    if len(grid) < 2:
        # not really a table — return as text lines
        return {"rows": [{"line": " ".join(c["text"] for c in sorted(r, key=lambda c: c["cx"]))}
                         for r in rows_raw],
                "headers": [], "n_rows": len(rows_raw), "method": "ocr_lines", "confidence": 0.4}

    headers = grid[0]
    if not all(headers):
        headers = [h or f"col_{i}" for i, h in enumerate(headers)]
    records = []
    for r in grid[1:]:
        rec = {headers[i] if i < len(headers) else f"col_{i}": v for i, v in enumerate(r)}
        if any(rec.values()):
            records.append(rec)
    return {"ok": True, "rows": records, "headers": headers, "n_rows": len(records),
            "method": "ocr_cluster", "confidence": round(min(0.85, 0.5 + 0.02 * len(records)), 2),
            "columns_detected": len(col_centers)}


# ---------------------------------------------------------------------------
# VLM escalation (optional, local)
# ---------------------------------------------------------------------------

_VLM_PIPE = None
_VLM_TRIED = False
# CPU-capable 0.9B document VLM by default; override with ABOM81_VLM_MODEL
# (e.g. "stepfun-ai/GOT-OCR-2.0-hf", "PaddlePaddle/PaddleOCR-VL").
VLM_MODEL = os.getenv("ABOM81_VLM_MODEL", "PaddlePaddle/PaddleOCR-VL")
_VLM_PROMPT = ("Extract every table in this image as JSON: a list of row objects "
               "with the column headers as keys. Return only JSON.")


def _load_vlm():
    """Lazy-load an image-to-text OCR VLM via transformers (the `vision-vlm` extra)."""
    global _VLM_PIPE, _VLM_TRIED
    if _VLM_TRIED:
        return _VLM_PIPE
    _VLM_TRIED = True
    try:
        from transformers import pipeline
        _VLM_PIPE = pipeline("image-text-to-text", model=VLM_MODEL,
                             trust_remote_code=True)
    except Exception:
        _VLM_PIPE = None
    return _VLM_PIPE


def _vlm_extract(data: bytes):
    """
    Escalate a hard screenshot (merged cells, dense/curved tables, handwriting) to a
    local document VLM. Returns a normalized {ok, rows, ...} dict, or None when the
    `vision-vlm` extra / model isn't available (caller falls back to OCR clustering).
    """
    pipe = _load_vlm()
    if pipe is None:
        return None
    import io
    from PIL import Image
    try:
        img = Image.open(io.BytesIO(data)).convert("RGB")
        messages = [{"role": "user", "content": [
            {"type": "image", "image": img}, {"type": "text", "text": _VLM_PROMPT}]}]
        out = pipe(text=messages, max_new_tokens=2048)
        text = out[0]["generated_text"][-1]["content"] if isinstance(out, list) else str(out)
        from abom81.util import load_json
        parsed = load_json(text[text.find("["):text.rfind("]") + 1] or text)
        rows = parsed if isinstance(parsed, list) else (parsed.get("rows") if isinstance(parsed, dict) else None)
        if not rows:
            return None
        headers = list(rows[0].keys()) if isinstance(rows[0], dict) else []
        return {"ok": True, "rows": rows, "headers": headers, "n_rows": len(rows),
                "method": "vlm", "model": VLM_MODEL, "confidence": 0.9}
    except Exception:
        return None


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


def _load_bytes(source) -> bytes:
    if isinstance(source, (bytes, bytearray)):
        return bytes(source)
    from pathlib import Path
    return Path(source).read_bytes()


def available() -> dict:
    out = {"ocr_cluster": False, "vlm": False}
    try:
        import rapidocr_onnxruntime  # noqa: F401
        out["ocr_cluster"] = True
    except Exception:
        pass
    try:
        import transformers  # noqa: F401
        out["vlm"] = True   # image-to-text pipeline available (model downloads on first use)
    except Exception:
        pass
    return out
