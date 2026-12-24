"""Isolated, local PDF extraction worker. Never executes document actions or follows links."""

import hashlib
import csv
import json
import math
import os
import sys
import subprocess
from pathlib import Path


def engine():
    try:
        import pymupdf
    except ImportError:
        raise ValueError("PDF extraction requires the v3 pdf-extraction extra") from None
    if pymupdf.VersionBind != "2.0":
        raise ValueError("This PDF adapter is verified with PyMuPDF 2.0")
    return pymupdf


def rect(value):
    return [round(float(v), 5) for v in value]


def simple(value):
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): simple(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [simple(v) for v in value]
    if type(value).__name__ in ("Rect", "Point", "Quad", "Matrix"):
        return simple(list(value))
    raise ValueError("Unsupported PDF metadata type: " + type(value).__name__)


class Worker:
    def __init__(self, spec, folder):
        self.spec, self.folder = spec, folder
        self.m = engine()
        self.payloads = []
        self.payload_bytes = 0

    def payload(self, data, kind, ext):
        self.payload_bytes += len(data)
        if len(data) > self.spec["max_blob_bytes"] or self.payload_bytes > self.spec["max_unit_bytes"]:
            raise ValueError("PDF payload exceeds blob/unit byte bound")
        name = f"payload-{len(self.payloads):06d}.bin"
        path = self.folder / name
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        index = len(self.payloads)
        self.payloads.append(
            {
                "file": name,
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "kind": kind,
                "extension": ext,
            }
        )
        return {"$payload": index}

    def inventory(self, doc):
        if doc.needs_pass:
            return {"state": "password_required", "pages": None, "attachments": []}
        if doc.page_count > self.spec["max_pages"] or doc.embfile_count() > self.spec["max_embedded_files"]:
            raise ValueError("PDF inventory exceeds page/embedded-file bound")
        attachments = [{"index": i, "info": simple(doc.embfile_info(i))} for i in range(doc.embfile_count())]
        return {
            "state": "ready",
            "pages": doc.page_count,
            "metadata": simple(doc.metadata),
            "permissions": doc.permissions,
            "repaired": doc.is_repaired,
            "outline": simple(doc.get_toc(simple=False)),
            "attachments": attachments,
        }

    def words(self, page, matrix=None):
        result = []
        for x0, y0, x1, y1, text, block, line, word in page.get_text("words", sort=False):
            box = self.m.Rect(x0, y0, x1, y1)
            if matrix is not None:
                box = box * matrix
            result.append({"text": text, "bbox": rect(box), "block": block, "line": line, "word": word})
            if len(result) > self.spec["max_words_per_page"]:
                raise ValueError("PDF word inventory exceeds max_words_per_page")
        return result

    def tables(self, page, method, matrix=None):
        if self.spec["tables"] == "off":
            return []
        found = page.find_tables(
            use_layout=self.spec["tables"] == "layout",
            strategy="text" if self.spec["tables"] == "text" else "lines",
        )
        result, cells = [], 0
        for table in found.tables:
            data = table.extract()
            rows = []
            for i, values in enumerate(data):
                row = []
                for j, value in enumerate(values):
                    cells += 1
                    if cells > self.spec["max_cells_per_page"]:
                        raise ValueError("PDF table cells exceed max_cells_per_page")
                    box = table.rows[i].cells[j]
                    if box is not None:
                        box = self.m.Rect(box)
                        if matrix is not None:
                            box = box * matrix
                        box = rect(box)
                    row.append(
                        {
                            "row": i,
                            "column": j,
                            "text": value,
                            "bbox": box,
                            "geometry": "cell" if box is not None else "unassigned_or_spanned",
                        }
                    )
                rows.append(row)
            box = self.m.Rect(table.bbox)
            if matrix is not None:
                box = box * matrix
            result.append(
                {
                    "method": method,
                    "bbox": rect(box),
                    "row_count": table.row_count,
                    "column_count": table.col_count,
                    "cells": rows,
                    "header": {"names": simple(table.header.names), "external": table.header.external},
                }
            )
        return result

    def ocr(self, page):
        rotation = page.rotation
        try:
            page.set_rotation(0)
            width, height = page.rect.width, page.rect.height
            pix = page.get_pixmap(dpi=self.spec["dpi"], colorspace=self.m.csRGB, alpha=False)
        finally:
            page.set_rotation(rotation)
        image, output = self.folder / "ocr-input.png", self.folder / "ocr"
        pix.save(image)
        with (self.folder / "ocr.log").open("wb") as log:
            result = subprocess.run(
                [
                    "tesseract",
                    str(image),
                    str(output),
                    "-l",
                    self.spec["language"],
                    "--psm",
                    str(self.spec.get("ocr_psm", 11)),
                    "pdf",
                    "tsv",
                ],
                stdout=log,
                stderr=log,
                timeout=self.spec["worker_timeout"],
                check=False,
            )
        if result.returncode:
            raise ValueError("tesseract_exit:" + str(result.returncode))
        tsv, pdf = output.with_suffix(".tsv"), output.with_suffix(".pdf")
        if (
            tsv.stat().st_size > self.spec["max_metadata_bytes"]
            or pdf.stat().st_size > self.spec["max_unit_bytes"]
        ):
            raise ValueError("OCR intermediate exceeds metadata/unit bound")
        words = []
        with tsv.open() as stream:
            for row in csv.DictReader(stream, delimiter="\t", quoting=csv.QUOTE_NONE):
                if row["level"] != "5" or not row["text"]:
                    continue
                x, y, w, h = [int(row[k]) for k in ("left", "top", "width", "height")]
                words.append(
                    {
                        "text": row["text"],
                        "bbox": rect(
                            (
                                x * width / pix.width,
                                y * height / pix.height,
                                (x + w) * width / pix.width,
                                (y + h) * height / pix.height,
                            )
                        ),
                        "confidence": float(row["conf"]),
                        "block": int(row["block_num"]),
                        "line": int(row["line_num"]),
                        "word": int(row["word_num"]),
                    }
                )
                if len(words) > self.spec["max_words_per_page"]:
                    raise ValueError("OCR exceeds max_words_per_page")
        return words, pdf, width

    def docling(self, page):
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions, TesseractCliOcrOptions, OcrMode
        from docling.datamodel.accelerator_options import AcceleratorOptions, AcceleratorDevice
        from docling.document_converter import DocumentConverter, PdfFormatOption
        import importlib.metadata

        if importlib.metadata.version("docling") != "2.145.0":
            raise ValueError("This adapter is verified with Docling 2.145.0")
        path = self.folder / "layout-input.pdf"
        with self.m.open() as single:
            single.insert_pdf(page.parent, from_page=page.number, to_page=page.number)
            single[0].set_rotation(0)
            height = single[0].rect.height
            single.save(path)
        options = PdfPipelineOptions(
            artifacts_path=self.spec["docling_models_dir"],
            do_ocr=self.spec["ocr"] != "never",
            do_table_structure=True,
            accelerator_options=AcceleratorOptions(num_threads=2, device=AcceleratorDevice.CPU),
            ocr_options=TesseractCliOcrOptions(
                mode=OcrMode.FULL_PAGE,
                lang=self.spec["language"].split("+"),
                psm=self.spec.get("ocr_psm", 11),
                scale=self.spec["dpi"] / 72,
            ),
        )
        converter = DocumentConverter(
            format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)}
        )
        conversion = converter.convert(path)
        if str(conversion.status.value) != "success":
            raise ValueError("Docling conversion incomplete: " + str(conversion.status))
        tables, cells = [], 0
        for table in conversion.document.tables:
            converted = []
            for cell in table.data.table_cells:
                cells += 1
                if cells > self.spec["max_cells_per_page"]:
                    raise ValueError("Docling table cells exceed max_cells_per_page")
                value = cell.model_dump(mode="json")
                value["bbox"] = rect(cell.bbox.to_top_left_origin(height).as_tuple()) if cell.bbox else None
                converted.append(value)
            boxes = [rect(p.bbox.to_top_left_origin(height).as_tuple()) for p in table.prov]
            tables.append(
                {
                    "method": "docling_tableformer",
                    "bbox": boxes[0] if boxes else None,
                    "row_count": table.data.num_rows,
                    "column_count": table.data.num_cols,
                    "table_cells": converted,
                    "self_ref": table.self_ref,
                }
            )
        return {
            "engine": "docling-2.145.0",
            "tables": tables,
            "confidence": conversion.confidence.model_dump(mode="json") if conversion.confidence else None,
        }

    def page(self, doc, number):
        if doc.needs_pass:
            raise ValueError("password_required")
        page = doc[number]
        native = self.words(page)
        image_info = page.get_image_info(xrefs=True)
        if (
            len(image_info) > self.spec["max_images_per_page"]
            or sum(i["width"] * i["height"] for i in image_info) > self.spec["max_image_pixels"]
        ):
            raise ValueError("PDF image inventory exceeds image/pixel bound")
        flags = self.m.TEXTFLAGS_DICT | self.m.TEXT_PRESERVE_IMAGES
        structure = page.get_text("dict", flags=flags, sort=False)
        spans, images = [], []
        for block in structure["blocks"]:
            if block["type"] == 0:
                for line in block["lines"]:
                    for span in line["spans"]:
                        spans.append(
                            {k: simple(span[k]) for k in ("text", "bbox", "font", "size", "flags", "color")}
                        )
            elif block["type"] == 1:
                value = {
                    k: simple(block.get(k)) for k in ("number", "bbox", "width", "height", "transform", "ext")
                }
                value["payload"] = self.payload(block["image"], "page_image", block["ext"])
                if block.get("mask"):
                    value["mask"] = self.payload(block["mask"], "image_mask", "png")
                images.append(value)
        widgets = []
        for widget in page.widgets() or []:
            widgets.append(
                {
                    "xref": widget.xref,
                    "name": widget.field_name,
                    "value": simple(widget.field_value),
                    "type": widget.field_type_string,
                    "flags": widget.field_flags,
                    "bbox": rect(widget.rect),
                    "label": widget.field_label,
                    "choices": simple(widget.choice_values),
                }
            )
        annotations = []
        for annot in page.annots() or []:
            value = {
                "xref": annot.xref,
                "type": simple(annot.type),
                "bbox": rect(annot.rect),
                "info": simple(annot.info),
                "vertices": simple(annot.vertices),
                "flags": annot.flags,
            }
            if annot.type[0] == self.m.PDF_ANNOT_FILE_ATTACHMENT:
                info = simple(annot.file_info)
                if info.get("size", 0) > self.spec["max_blob_bytes"]:
                    raise ValueError("Annotated attachment exceeds max_blob_bytes")
                value.update(
                    file_info=info, payload=self.payload(annot.get_file(), "annotation_attachment", "bin")
                )
            annotations.append(value)
        visible_chars = sum(len(w["text"]) for w in native if "\ufffd" not in w["text"])
        area = max(1, page.rect.width * page.rect.height)
        image_area = sum(max(0, self.m.Rect(i["bbox"]).get_area()) for i in image_info)
        vectors = sum(1 for item in page.get_bboxlog() if item[0] in ("fill-path", "stroke-path"))
        reasons = []
        if visible_chars < self.spec["min_native_chars"]:
            reasons.append("sparse_native_text")
        if image_area / area >= self.spec["image_ocr_fraction"]:
            reasons.append("substantial_image_area")
        if any("\ufffd" in w["text"] for w in native):
            reasons.append("unmapped_native_glyphs")
        if vectors >= self.spec["vector_ocr_threshold"]:
            reasons.append("dense_vector_content")
        needs_ocr = self.spec["ocr"] == "always" or self.spec["ocr"] == "auto" and bool(reasons)
        dpi = self.spec["dpi"]
        pixels = math.ceil(page.rect.width * dpi / 72) * math.ceil(page.rect.height * dpi / 72)
        retain_previews = self.spec.get("retain_previews", True)
        layout_requested = self.spec.get("docling_models_dir") and self.spec["tables"] != "off"
        # Native table processing may rasterize internally for layout or header analysis.
        render_required = retain_previews or needs_ocr or self.spec["tables"] != "off"
        if render_required and pixels > self.spec["max_render_pixels"]:
            raise ValueError("PDF rendered page exceeds max_render_pixels")
        preview = None
        if retain_previews:
            pix = page.get_pixmap(dpi=dpi, colorspace=self.m.csRGB, alpha=False)
            preview = self.payload(pix.tobytes("png"), "page_preview", "png")
        tables = self.tables(page, "native_" + self.spec["tables"])
        ocr_words, additional = [], []
        ocr_state = "not_requested" if self.spec["ocr"] == "never" else "not_needed"
        issues = []
        if self.spec["ocr"] == "never" and reasons:
            issues.append("ocr_not_performed_for_flagged_page")
        if needs_ocr:
            try:
                ocr_words, searchable, width = self.ocr(page)
                with self.m.open(searchable) as ocr_doc:
                    ocr_page = ocr_doc[0]
                    scale = width / ocr_page.rect.width
                    matrix = self.m.Matrix(scale, scale)
                    readable = [self.m.Rect(w["bbox"]) for w in native if "\ufffd" not in w["text"]]
                    for word in ocr_words:
                        box = self.m.Rect(word["bbox"])
                        if not any(
                            (box & old).get_area() >= 0.5 * max(box.get_area(), 1) for old in readable
                        ):
                            additional.append(word)
                    if self.spec["tables"] != "off":
                        for table in self.tables(ocr_page, "ocr_" + self.spec["tables"], matrix):
                            box = self.m.Rect(table["bbox"])
                            if not any(
                                (box & self.m.Rect(t["bbox"])).get_area() >= 0.8 * max(box.get_area(), 1)
                                for t in tables
                            ):
                                tables.append(table)
                ocr_state = "performed"
                if ocr_words and sum(w["confidence"] for w in ocr_words) / len(ocr_words) < self.spec.get(
                    "min_ocr_confidence", 60
                ):
                    issues.append("low_mean_ocr_confidence")
            except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
                ocr_state = "failed"
                issues.append("ocr_failed:" + str(exc)[:500])
        layout = None
        if layout_requested:
            try:
                layout = self.docling(page)
            except Exception as exc:
                issues.append("docling_failed:" + type(exc).__name__ + ":" + str(exc)[:500])
        native_text = page.get_text("text", sort=False)
        return {
            "kind": "page",
            "number": number + 1,
            "width": page.rect.width,
            "height": page.rect.height,
            "unrotated_width": page.cropbox.width,
            "unrotated_height": page.cropbox.height,
            "rotation": page.rotation,
            "cropbox": rect(page.cropbox),
            "mediabox": rect(page.mediabox),
            "coordinates": "unrotated_page_points",
            "native_text": native_text,
            "text": native_text + ("\n" + " ".join(w["text"] for w in additional) if additional else ""),
            "native_words": native,
            "native_spans": spans,
            "ocr_words": ocr_words,
            "additional_ocr_words": additional,
            "ocr": {"state": ocr_state, "reasons": reasons, "language": self.spec["language"], "dpi": dpi},
            "tables": tables,
            "layout": layout,
            "images": images,
            "image_inventory": simple([{k: v for k, v in i.items() if k != "digest"} for i in image_info]),
            "form_fields": widgets,
            "annotations": annotations,
            "links": simple(page.get_links()),
            **({"preview": preview} if retain_previews else {}),
            "issues": issues,
        }

    def run(self):
        with self.m.open(self.spec["file"]) as doc:
            if not doc.is_pdf:
                raise ValueError("Selected source is not a PDF")
            mode = self.spec["mode"]
            if mode == "inventory":
                value = self.inventory(doc)
            elif mode == "page":
                value = self.page(doc, self.spec["number"])
            else:
                index = self.spec["number"]
                info = simple(doc.embfile_info(index))
                if info.get("size", 0) > self.spec["max_blob_bytes"]:
                    raise ValueError("Embedded file exceeds max_blob_bytes")
                value = {
                    "kind": "embedded_file",
                    "index": index,
                    "info": info,
                    "payload": self.payload(doc.embfile_get(index), "embedded_file", "bin"),
                    "issues": [],
                }
        return {"value": simple(value), "payloads": self.payloads, "engine": self.m.VersionBind}


def main():
    request, output = map(Path, sys.argv[1:])
    spec = json.loads(request.read_text())
    # Bounds CPU consumption even if the controlling process is terminated mid-decode.
    if os.name == "posix":
        import resource

        seconds = math.ceil(spec["worker_timeout"] * 2)
        resource.setrlimit(resource.RLIMIT_CPU, (seconds, seconds + 1))
    try:
        value = Worker(spec, output.parent).run()
        raw = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
        if len(raw) > spec["max_metadata_bytes"]:
            raise ValueError("Worker metadata exceeds max_metadata_bytes")
        output.write_bytes(raw)
    except Exception as exc:
        output.write_text(json.dumps({"error": type(exc).__name__ + ": " + str(exc)[:1000]}))
        raise SystemExit(2)


if __name__ == "__main__":
    main()
