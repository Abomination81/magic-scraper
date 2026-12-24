"""Sparse OOXML items in deterministic package/worksheet order."""

import fnmatch
import re
from collections import defaultdict
from .spreadsheet_spec import SpreadsheetProblem
from .spreadsheet_xml import Tree, child, children, events, local, namespace, rich_text

SHEET_NS = {
    "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "http://purl.oclc.org/ooxml/spreadsheetml/main",
}
REL_NS = {
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "http://purl.oclc.org/ooxml/officeDocument/relationships",
}


def item(kind, record, part, *, index=None, sheet=None, address=None):
    return {
        "kind": kind,
        "record": record,
        "part": part,
        "ref_index": index,
        "sheet": sheet,
        "address": address,
    }


def number(value, label, minimum=0, maximum=2**31 - 1):
    if not isinstance(value, str) or not value.isascii() or not value.isdigit():
        raise SpreadsheetProblem("invalid_" + label)
    result = int(value)
    if not minimum <= result <= maximum:
        raise SpreadsheetProblem("invalid_" + label)
    return result


def coordinate(value):
    match = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]{0,6})", value)
    if not match:
        raise SpreadsheetProblem("invalid_cell_coordinate")
    col = 0
    for ch in match[1]:
        col = col * 26 + ord(ch) - 64
    row = int(match[2])
    if col > 16384 or row > 1048576:
        raise SpreadsheetProblem("cell_coordinate_out_of_bounds")
    return row, col


def address(row, col):
    letters = ""
    while col:
        col, remainder = divmod(col - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters + str(row)


def checked_root(tag, expected):
    if local(tag) != expected or namespace(tag) not in SHEET_NS:
        raise SpreadsheetProblem("unsupported_spreadsheet_xml_namespace_or_root")


def components(archive, part, shared=False):
    path, tree, section_counts = [], None, defaultdict(int)
    with archive.open(part) as stream:
        for event, tag, attrs in events(stream, archive.request, archive.tick):
            if event == "start":
                path.append(local(tag))
                if len(path) == 1:
                    checked_root(tag, "sst" if shared else "styleSheet")
                    yield item("string_table" if shared else "style_table", {"attributes": attrs}, part)
                elif tree is None and (shared and len(path) == 2 or not shared and len(path) == 3):
                    tree = Tree(archive.request.max_metadata_bytes)
                elif not shared and len(path) == 2:
                    yield item("style_section", {"section": path[-1], "attributes": attrs}, part)
            if tree is not None:
                tree.add(event, tag, attrs)
                if event == "end" and not tree.stack:
                    section = path[-2]
                    node = tree.root
                    if shared:
                        if local(node["tag"]) != "si" or namespace(node["tag"]) not in SHEET_NS:
                            raise SpreadsheetProblem("unknown_shared_string_item")
                        index = section_counts["sst"]
                        section_counts["sst"] += 1
                        yield item(
                            "shared_string", {"value": rich_text(node), "xml": node}, part, index=index
                        )
                    else:
                        index = section_counts[section]
                        section_counts[section] += 1
                        if section == "numFmts":
                            index = number(node["attributes"].get("numFmtId"), "number_format_id")
                        yield item("style:" + section, {"xml": node}, part, index=index)
                    tree = None
            if event == "end":
                path.pop()


def worksheet(archive, part, sheet):
    path, tree, role = [], None, None
    row, col, cell_count = 0, 0, 0
    min_row = min_col = None
    max_row = max_col = 0
    containers = {"sheetData", "cols", "mergeCells", "hyperlinks"}
    with archive.open(part) as stream:
        for event, tag, attrs in events(stream, archive.request, archive.tick):
            if event == "start":
                path.append(local(tag))
                if len(path) == 1:
                    checked_root(tag, "worksheet")
                    yield item("worksheet_root", {"attributes": attrs}, part, sheet=sheet)
                if tree is None:
                    if len(path) == 3 and path[-2:] == ["sheetData", "row"] and namespace(tag) in SHEET_NS:
                        row = number(attrs.get("r", str(row + 1)), "row_coordinate", 1, 1048576)
                        col = 0
                        yield item("row", {"row": row, "attributes": attrs}, part, sheet=sheet)
                    elif len(path) == 2 and path[-1] in containers and namespace(tag) in SHEET_NS:
                        yield item(
                            "worksheet_section", {"section": path[-1], "attributes": attrs}, part, sheet=sheet
                        )
                    elif (
                        len(path) == 2
                        or len(path) == 3
                        and path[-2] in containers
                        or len(path) == 4
                        and path[-2] == "row"
                    ):
                        role = (
                            "cell"
                            if path[-3:] == ["sheetData", "row", "c"] and namespace(tag) in SHEET_NS
                            else "worksheet_metadata"
                        )
                        tree = Tree(
                            archive.request.max_record_bytes
                            if role == "cell"
                            else archive.request.max_metadata_bytes
                        )
            if tree is not None:
                tree.add(event, tag, attrs)
                if event == "end" and not tree.stack:
                    node = tree.root
                    if role == "cell":
                        explicit = node["attributes"].get("r")
                        effective = explicit or address(row, col + 1)
                        actual_row, col = coordinate(effective)
                        if actual_row != row:
                            raise SpreadsheetProblem("cell_row_coordinate_mismatch")
                        value, formula, inline = child(node, "v"), child(node, "f"), child(node, "is")
                        if any(len(children(node, key)) > 1 for key in ("v", "f", "is")):
                            raise SpreadsheetProblem("duplicate_cell_value_or_formula")
                        typ = node["attributes"].get("t", "n")
                        if typ not in {"n", "b", "e", "s", "str", "inlineStr", "d"}:
                            raise SpreadsheetProblem("unsupported_cell_type")
                        record = {
                            "address": effective,
                            "row": row,
                            "column": col,
                            "explicit_address": explicit,
                            "type": typ,
                            "raw_value_present": value is not None,
                            "raw_value": value["text"] if value is not None else None,
                            "formula": formula,
                            "inline_string": inline,
                            "style_index": number(node["attributes"].get("s", "0"), "style_index"),
                            "xml": node,
                        }
                        if typ == "s":
                            record["shared_string_index"] = number(record["raw_value"], "shared_string_index")
                        cell_count += 1
                        min_row, min_col = min(min_row or row, row), min(min_col or col, col)
                        max_row, max_col = max(max_row, row), max(max_col, col)
                        yield item("cell", record, part, sheet=sheet, address=effective)
                    else:
                        yield item(role, {"xml": node, "parent_path": path[:-1]}, part, sheet=sheet)
                    tree = None
            if event == "end":
                path.pop()
    yield item(
        "worksheet_observed",
        {
            "cells": cell_count,
            "minimum_row": min_row,
            "maximum_row": max_row,
            "minimum_column": min_col,
            "maximum_column": max_col,
        },
        part,
        sheet=sheet,
    )


def workbook_items(archive, request):
    for name, record in archive.inventory():
        yield item("part", record, name)
    content_types = archive.xml("[Content_Types].xml")
    if local(content_types["tag"]) != "Types":
        raise SpreadsheetProblem("invalid_content_types")
    yield item("content_types", {"xml": content_types}, "[Content_Types].xml")
    root_rels = archive.relationships("")
    office = [r for r in root_rels if r["Type"].endswith("/officeDocument") and not r.get("external")]
    if len(office) != 1:
        raise SpreadsheetProblem("workbook_relationship_unresolved")
    book = office[0]["resolved_part"]
    doc = archive.xml(book)
    checked_root(doc["tag"], "workbook")
    yield item("package_relationships", {"relationships": root_rels}, "_rels/.rels")
    yield item("workbook", {"xml": doc}, book)
    relationships = archive.relationships(book)
    yield item("workbook_relationships", {"relationships": relationships}, book)
    for typ, shared in (("sharedStrings", True), ("styles", False)):
        selected = [r for r in relationships if r["Type"].endswith("/" + typ) and not r.get("external")]
        if len(selected) > 1:
            raise SpreadsheetProblem("duplicate_workbook_component")
        if selected:
            yield from components(archive, selected[0]["resolved_part"], shared)
    sheets_node = child(doc, "sheets")
    sheets = children(sheets_node, "sheet") if sheets_node else []
    if len(sheets) > request.max_sheets:
        raise SpreadsheetProblem("sheet_count_budget")
    ids, names = set(), set()
    relationships = {r["Id"]: r for r in relationships}
    for index, sheet in enumerate(sheets, 1):
        attrs = sheet["attributes"]
        sid, name = attrs.get("sheetId"), attrs.get("name")
        if not sid or not name or sid in ids or name in names:
            raise SpreadsheetProblem("invalid_or_duplicate_sheet")
        ids.add(sid)
        names.add(name)
        rid = next((v for k, v in attrs.items() if local(k) == "id" and namespace(k) in REL_NS), None)
        rel = relationships.get(rid)
        if not rel or rel.get("external"):
            raise SpreadsheetProblem("sheet_relationship_unresolved")
        part = rel["resolved_part"]
        selected = (
            rel["Type"].endswith("/worksheet")
            and any(fnmatch.fnmatchcase(name, p) for p in request.sheets)
            and not any(fnmatch.fnmatchcase(name, p) for p in request.exclude_sheets)
        )
        yield item(
            "sheet",
            {
                "ordinal": index,
                "attributes": attrs,
                "relationship": rel,
                "selected": selected,
                "coverage": "worksheet_cells_and_metadata" if selected else "original_part_inventory_only",
            },
            part,
            sheet=index,
        )
        yield item("sheet_relationships", {"relationships": archive.relationships(part)}, part, sheet=index)
        if selected:
            yield from worksheet(archive, part, index)
