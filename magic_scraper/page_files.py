"""Bounded, magic-byte-validated inline extraction for direct file URLs in compact scrape."""

from __future__ import annotations

from collections import defaultdict
import hashlib
from io import BytesIO
import math
import re
import tempfile
from pathlib import Path
from time import monotonic
from urllib.parse import unquote, urlsplit
import zipfile
import zlib

from .page_extract import Page, absolute, disposition_name, extract_page
from .page_tables import tabular
from .page_workbook import read_workbook, workbook_url
from .parquet import ParquetRequest, arrow, open_parquet, schema_check
from .urls import safe_url

BINARY_MAGIC_PREFIXES = (
    b"PK\x03\x04",
    b"PAR1",
    b"%PDF-",
    b"\x1f\x8b",
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF87a",
    b"GIF89a",
    b"Rar!\x1a\x07",
    b"7z\xbc\xaf\x27\x1c",
)

MAX_INLINE_PARQUET_ROWS = 25_000
MAX_INLINE_PARQUET_BYTES = 16_000_000
MAX_INLINE_PDF_PAGES = 50
MAX_INLINE_PDF_TABLES = 100
MAX_INLINE_DECOMPRESSED_BYTES = 20_000_000


def is_binary_payload(payload: bytes) -> bool:
    if not payload:
        return False
    if payload.startswith(BINARY_MAGIC_PREFIXES):
        return True
    if payload.startswith((b"\xff\xfe", b"\xfe\xff")):
        return False
    return b"\x00" in payload[:4096]


def _declared_kind(url: str, headers: dict[str, str]) -> str:
    mime = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    name = (disposition_name(headers) or unquote(urlsplit(url).path)).lower()
    if (
        workbook_url(url)
        or name.endswith(".xlsx")
        or mime == ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    ):
        return "xlsx"
    if name.endswith(".parquet") or mime in ("application/vnd.apache.parquet", "application/x-parquet"):
        return "parquet"
    if name.endswith(".pdf") or mime == "application/pdf":
        return "pdf"
    return ""


def _is_html_payload(payload: bytes, headers: dict[str, str]) -> bool:
    mime = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    head = payload.lstrip()[:32].lower()
    return "html" in mime or head.startswith((b"<!doctype html", b"<html", b"<head", b"<title", b"<body"))


def _is_ooxml_workbook(payload: bytes) -> bool:
    if not payload.startswith(b"PK\x03\x04"):
        return False
    try:
        with zipfile.ZipFile(BytesIO(payload)) as archive:
            names = set(archive.namelist()[:2000])
            return "xl/workbook.xml" in names
    except zipfile.BadZipFile:
        return False


def _is_parquet_magic(payload: bytes) -> bool:
    return len(payload) >= 12 and payload[:4] == b"PAR1" and payload[-4:] == b"PAR1"


def _parquet_scalar(scalar, pa):
    if not scalar.is_valid:
        return None
    kind = scalar.type
    if pa.types.is_struct(kind):
        return {field.name: _parquet_scalar(scalar[field.name], pa) for field in kind}
    if pa.types.is_list(kind) or pa.types.is_large_list(kind) or pa.types.is_fixed_size_list(kind):
        return [_parquet_scalar(item, pa) for item in scalar.values]
    if pa.types.is_map(kind):
        return [
            [_parquet_scalar(k, pa), _parquet_scalar(v, pa)]
            for k, v in zip(scalar.values.field(0), scalar.values.field(1))
        ]
    if pa.types.is_dictionary(kind):
        return _parquet_scalar(scalar.value, pa)
    if pa.types.is_binary(kind) or pa.types.is_large_binary(kind) or pa.types.is_fixed_size_binary(kind):
        raw = scalar.as_py()
        return {"$binary": {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}}
    if pa.types.is_decimal(kind):
        return str(scalar.as_py())
    if pa.types.is_temporal(kind):
        val = scalar.as_py()
        return val.isoformat() if hasattr(val, "isoformat") else str(val)
    val = scalar.as_py()
    if isinstance(val, float) and not math.isfinite(val):
        return None
    return val


def read_parquet_bytes(payload: bytes) -> Page:
    if not _is_parquet_magic(payload):
        raise ValueError("invalid_parquet_magic")
    pa, _ = arrow()
    deadline = monotonic() + 12
    with tempfile.TemporaryDirectory(prefix="magic-parquet-") as folder:
        path = Path(folder) / "source.parquet"
        path.write_bytes(payload)
        path.chmod(0o600)
        request = ParquetRequest(source_dir=folder, max_footer_bytes=min(16_000_000, max(1024, len(payload))))
        parquet_file = open_parquet(path, request)
        schema = parquet_file.schema_arrow
        schema_check(schema)
        columns = [{"field": f.name, "type": str(f.type), "nullable": f.nullable} for f in schema]
        total_rows = parquet_file.metadata.num_rows
        page = Page("parquet")
        page.sections["columns"] = columns
        page.sections["metadata"] = [
            {
                "rows": total_rows,
                "row_groups": parquet_file.metadata.num_row_groups,
                "columns": len(columns),
            }
        ]
        rows = []
        remaining = MAX_INLINE_PARQUET_BYTES
        names = [f.name for f in schema]
        for batch in parquet_file.iter_batches(batch_size=256):
            if monotonic() > deadline:
                page.warnings.append("parquet_time_limit")
                break
            cols = [batch.column(i) for i in range(batch.num_columns)]
            for row_idx in range(batch.num_rows):
                if len(rows) >= MAX_INLINE_PARQUET_ROWS or remaining <= 0:
                    page.warnings.append("parquet_row_limit")
                    page.records("parquet_row_groups", rows)
                    return page
                record = {name: _parquet_scalar(col[row_idx], pa) for name, col in zip(names, cols)}
                remaining -= sum(len(str(k)) + len(str(v)) + 6 for k, v in record.items())
                rows.append(record)
        page.records("parquet_row_groups", rows)
        return page


def _clean_cell(value) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def read_pdf_bytes(payload: bytes, base_url: str) -> Page:
    if not payload.startswith(b"%PDF-"):
        raise ValueError("invalid_pdf_magic")
    try:
        import pymupdf
    except ImportError:
        raise ValueError("PDF extraction requires pymupdf") from None

    deadline = monotonic() + 15
    page = Page("pdf")
    with pymupdf.open(stream=payload, filetype="pdf") as doc:
        if doc.needs_pass:
            page.warnings.append("pdf_password_required")
            return page
        meta = doc.metadata or {}
        page.title = (meta.get("title") or "").strip()[:500]
        metadata = [{"name": "page_count", "content": str(doc.page_count)}]
        for key in ("title", "author", "subject", "Creator", "Producer"):
            val = (meta.get(key) or meta.get(key.lower()) or "").strip()
            if val:
                metadata.append({"name": key.lower(), "content": val[:500]})
        page.sections["metadata"] = metadata

        limit = min(doc.page_count, MAX_INLINE_PDF_PAGES)
        if doc.page_count > limit:
            page.warnings.append("pdf_page_limit")

        text_lines = []
        links, seen_links = [], set()
        table_summaries = []
        grouped_tables: dict[tuple[str, ...], list[str]] = defaultdict(list)
        table_index = 0

        for idx in range(limit):
            if monotonic() > deadline:
                page.warnings.append("pdf_time_limit")
                break
            pdf_page = doc[idx]
            lines = [
                cleaned
                for raw in pdf_page.get_text("text").splitlines()
                if (cleaned := re.sub(r"\s+", " ", raw).strip())
            ]
            text_lines.extend(lines)

            for link in pdf_page.get_links():
                uri = link.get("uri")
                target = safe_url(absolute(uri, base_url)) if isinstance(uri, str) else ""
                if target and target not in seen_links and len(links) < 2000:
                    seen_links.add(target)
                    links.append({"url": target, "page": idx + 1, "kind": "pdf_uri"})

            page_tables = 0
            if table_index < MAX_INLINE_PDF_TABLES:
                found = pdf_page.find_tables()
                for detected in found.tables:
                    if table_index >= MAX_INLINE_PDF_TABLES:
                        page.warnings.append("pdf_table_limit")
                        break
                    extracted = [[_clean_cell(cell) for cell in row] for row in detected.extract()]
                    non_empty = [row for row in extracted if any(row)]
                    if len(non_empty) < 2 or not any(non_empty[0]):
                        continue
                    width = max(len(r) for r in non_empty)
                    active_cols = [
                        col
                        for col in range(width)
                        if any((r[col] if col < len(r) else "") for r in non_empty)
                    ]
                    pruned = [[r[col] if col < len(r) else "" for col in active_cols] for r in non_empty]
                    if len(pruned) < 2 or not any(pruned[0]):
                        continue
                    entries = list(tabular(pruned[0], pruned[1:]))
                    if not entries:
                        continue
                    table_index += 1
                    page_tables += 1
                    section = f"table_{table_index}"
                    page.sections[section] = entries
                    signature = tuple(k.lower() for k in entries[0])
                    grouped_tables[signature].append(section)
                    table_summaries.append(
                        {
                            "section": section,
                            "page": idx + 1,
                            "rows": len(entries),
                            "columns": len(entries[0]),
                            "selected": False,
                        }
                    )

            page.sections.setdefault("pdf_pages", []).append(
                {"page": idx + 1, "lines": len(lines), "tables": page_tables}
            )

        if text_lines:
            page.sections["text"] = text_lines
        if links:
            page.sections["links"] = links
        if table_summaries:
            best_sig = max(
                grouped_tables,
                key=lambda sig: sum(len(page.sections[sec]) for sec in grouped_tables[sig]),
            )
            chosen_sections = set(grouped_tables[best_sig])
            merged = []
            for sec in grouped_tables[best_sig]:
                merged.extend(page.sections[sec])
            for info in table_summaries:
                info["selected"] = info["section"] in chosen_sections
            page.sections["tables"] = table_summaries
            page.records("pdf_tables", merged)
        elif text_lines:
            page.method = "pdf_text"
    return page


def _decompress_gzip(payload: bytes) -> tuple[bytes | None, str]:
    inflator = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        chunk = inflator.decompress(payload, MAX_INLINE_DECOMPRESSED_BYTES + 1)
    except zlib.error as exc:
        raise ValueError("invalid_gzip_stream") from exc
    if len(chunk) > MAX_INLINE_DECOMPRESSED_BYTES or inflator.unconsumed_tail:
        return None, "compressed_stream_exceeds_inline_limit"
    return chunk, ""


def _strip_gz_headers(url: str, headers: dict[str, str]) -> tuple[str, dict[str, str]]:
    adjusted = dict(headers)
    mime = adjusted.get("content-type", "").lower()
    if any(token in mime for token in ("gzip", "x-gzip", "octet-stream")):
        adjusted["content-type"] = ""
    disp = adjusted.get("content-disposition", "")
    if disp.lower().endswith(('.gz"', ".gz")):
        adjusted["content-disposition"] = re.sub(r"\.gz(\"|$)", r"\1", disp, flags=re.I)
    parts = urlsplit(url)
    if parts.path.lower().endswith(".gz"):
        stripped_path = parts.path[:-3]
        rebuilt = parts._replace(path=stripped_path).geturl()
        return rebuilt, adjusted
    return url, adjusted


def extract_observation(
    obs, url: str, selection, row_path: str | None = None, *, _depth: int = 0, fast_css: bool = False
) -> Page:
    payload = obs.body_bytes
    headers = obs.headers or {}
    if not payload:
        return extract_page(obs.body, url, headers, selection, row_path, fast_css=fast_css)

    if _is_html_payload(payload, headers):
        text = obs.body or payload.decode("utf-8", errors="replace")
        return extract_page(text, url, headers, selection, row_path, fast_css=fast_css)

    if payload.startswith(b"\x1f\x8b") and _depth == 0:
        inner, limit_warning = _decompress_gzip(payload)
        if inner is None:
            return Page("file", warnings=[limit_warning])
        inner_url, inner_headers = _strip_gz_headers(url, headers)
        clone = obs.model_copy(
            update={
                "body_bytes": inner,
                "body": "" if is_binary_payload(inner) else inner.decode("utf-8", errors="replace"),
                "headers": inner_headers,
            }
        )
        return extract_observation(clone, inner_url, selection, row_path, _depth=1, fast_css=fast_css)

    declared = _declared_kind(url, headers)
    if _is_parquet_magic(payload):
        return read_parquet_bytes(payload)
    if declared == "parquet":
        raise ValueError("invalid_parquet_magic")

    if payload.startswith(b"%PDF-"):
        return read_pdf_bytes(payload, url)
    if declared == "pdf":
        raise ValueError("invalid_pdf_magic")

    if _is_ooxml_workbook(payload):
        return read_workbook(payload)
    if declared == "xlsx":
        raise ValueError("invalid_or_unsupported_workbook")

    if is_binary_payload(payload):
        return Page("file", warnings=["use_download_resource_or_collect_site"])

    text = obs.body or payload.decode("utf-8", errors="replace")
    return extract_page(text, url, headers, selection, row_path, fast_css=fast_css)
