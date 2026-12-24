"""Compact, bounded preview of tabular XLSX downloads, using the specialist OOXML parser."""

import tempfile
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qs, urlsplit
from zipfile import BadZipFile

from .page_extract import Page
from .page_tables import tabular
from .spreadsheet_archive import Archive
from .spreadsheet_reader import workbook_items
from .spreadsheet_spec import SpreadsheetRequest, SpreadsheetProblem
from .spreadsheet_xml import rich_text


def workbook_url(url):
    parts = urlsplit(url)
    return parts.path.lower().endswith(".xlsx") or any(
        key.lower() in ("format", "_format") and vals == ["xlsx"]
        for key, vals in parse_qs(parts.query).items()
    )


def read_workbook(payload):
    """Return values only. Never evaluate formulas, macros or external references."""
    try:
        with tempfile.NamedTemporaryFile(suffix=".xlsx") as file:
            file.write(payload)
            file.flush()
            return parse_file(Path(file.name))
    except (BadZipFile, SpreadsheetProblem, KeyError, IndexError) as exc:
        raise ValueError("invalid_or_unsupported_workbook") from exc


def parse_file(path):
    request = SpreadsheetRequest(
        source_dir=str(path.parent),
        max_parts=1000,
        max_sheets=25,
        max_part_bytes=24_000_000,
        max_expanded_bytes=48_000_000,
        max_xml_bytes=24_000_000,
    )
    page = Page("xlsx")
    deadline = monotonic() + 12

    def tick():
        if monotonic() > deadline:
            raise SpreadsheetProblem("workbook_time_limit")

    strings = {}
    sheets = {}
    cells = 0
    remaining = 16_000_000
    with Archive(path, request, tick) as archive:
        for item in workbook_items(archive, request):
            kind, record = item["kind"], item["record"]
            if kind == "shared_string":
                strings[item["ref_index"]] = record["value"]
            elif kind == "sheet":
                attrs = record["attributes"]
                if record["selected"] and attrs.get("state", "visible") == "visible":
                    sheets[item["sheet"]] = (attrs["name"], {})
            elif kind == "cell" and item["sheet"] in sheets:
                cells += 1
                if cells > 200_000 or record["column"] > 512:
                    raise SpreadsheetProblem("compact_cell_limit")
                if record["formula"] is not None and "formula_cached_values_only" not in page.warnings:
                    page.warnings.append("formula_cached_values_only")
                value = record["raw_value"]
                if record["type"] == "s":
                    value = strings[record["shared_string_index"]]
                elif record["inline_string"]:
                    value = rich_text(record["inline_string"])
                row = sheets[item["sheet"]][1].setdefault(record["row"], {})
                if record["column"] in row:
                    raise SpreadsheetProblem("duplicate_coordinate")
                row[record["column"]] = value or ""
                remaining -= len(value or "") + 8
                if remaining < 0:
                    raise SpreadsheetProblem("workbook_expansion_limit")
    budget = 500_000
    for number, (name, rows) in sheets.items():
        if not rows:
            continue
        width = max(max(r) for r in rows.values())
        budget -= len(rows) * width
        if budget < 0:
            raise SpreadsheetProblem("workbook_sparse_limit")
        values = (
            [r.get(c, "") for c in range(1, width + 1)] for _, r in sorted(rows.items()) if any(r.values())
        )
        headers = next(values, [])
        if not headers:
            continue
        if sum(len(v) for v in headers) * len(rows) > 32_000_000:
            raise SpreadsheetProblem("header_expansion_limit")
        entries = list(tabular(headers, values))
        section = f"sheet_{number}"
        page.sections[section] = entries
        page.sections.setdefault("sheets", []).append(
            {"name": name, "section": section, "rows": len(entries)}
        )
        if len(entries) > len(page.sections.get("records", [])):
            page.records("worksheet_headers", entries)
            page.title = name
    return page
