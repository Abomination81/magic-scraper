"""Indexed component lookup and streaming spreadsheet checkpoint validation."""

import hashlib
from .batch_spec import digest
from .dataset_source import decode
from .spreadsheet_reader import coordinate, number
from .spreadsheet_spec import SpreadsheetProblem
from .spreadsheet_xml import rich_text

EMPTY = hashlib.sha256(b"").hexdigest()


def envelope(source, ordinal, item):
    location = {"file": source, "item": ordinal, "kind": item["kind"], "part": item["part"]}
    if item["sheet"] is not None:
        location["sheet"] = item["sheet"]
    if item["ref_index"] is not None:
        location["component_index"] = item["ref_index"]
    return {"_source": location, "record": item["record"]}


def resolve_cells(db, source, batch, maximum, batch_maximum):
    """Three component kinds in bounded indexed chunks; never one query per cell."""
    pending = {(r["kind"], r["ref_index"]): r["record"] for r in batch if r["ref_index"] is not None}
    loaded_bytes = 0

    def lookup(kind, indices):
        nonlocal loaded_bytes
        found = {i: pending[(kind, i)] for i in indices if (kind, i) in pending}
        missing = sorted(indices - found.keys())
        for start in range(0, len(missing), 500):
            chunk = missing[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            for index, raw, size in db.execute(
                "SELECT ref_index,substr(body,1,?),length(CAST(body AS BLOB)) FROM items "
                "WHERE source=? AND kind=? AND ref_index IN (" + placeholders + ")",
                (maximum + 1, source, kind, *chunk),
            ):
                if size > maximum:
                    raise ValueError("Spreadsheet component exceeds metadata bound")
                loaded_bytes += size
                if loaded_bytes > batch_maximum:
                    raise SpreadsheetProblem("component_batch_byte_budget")
                found[index] = decode(raw)["record"]
        return found

    cells = [r["record"] for r in batch if r["kind"] == "cell"]
    strings = lookup("shared_string", {c["shared_string_index"] for c in cells if "shared_string_index" in c})
    styles = lookup("style:cellXfs", {c["style_index"] for c in cells})
    formats = lookup(
        "style:numFmts",
        {number(s["xml"]["attributes"].get("numFmtId", "0"), "number_format_id") for s in styles.values()},
    )

    def resolve(item):
        if item["kind"] != "cell":
            return item
        c = item["record"]
        if c["type"] == "s":
            shared = strings.get(c["shared_string_index"])
            if shared is None:
                raise SpreadsheetProblem("missing_shared_string")
            c["value"] = shared["value"]
        elif c["type"] == "inlineStr":
            c["value"] = rich_text(c["inline_string"]) if c["inline_string"] is not None else None
        else:
            c["value"] = c["raw_value"]
        style = styles.get(c["style_index"])
        if style is None and c["style_index"] != 0:
            raise SpreadsheetProblem("missing_cell_style")
        fmt = number(style["xml"]["attributes"].get("numFmtId", "0"), "number_format_id") if style else 0
        declared = formats.get(fmt)
        if fmt >= 164 and declared is None:
            raise SpreadsheetProblem("missing_custom_number_format")
        c["style"] = {
            "index": c["style_index"],
            "implicit_default": style is None,
            "number_format_id": fmt,
            "format_code": declared["xml"]["attributes"].get("formatCode")
            if declared
            else "General"
            if fmt == 0
            else None,
            "custom_format": declared is not None,
        }
        return item

    return resolve


def checkpoint_rows(db, maximum, tick=lambda: None):
    cell_ordinal = 0
    for key, saved, expected_chain, complete in db.execute(
        "SELECT source,next_item,chain,complete FROM streams ORDER BY source"
    ):
        if saved < 0 or complete not in (0, 1):
            raise ValueError("Spreadsheet cursor corrupt")
        seen, chain = 0, EMPTY
        for ordinal, kind, raw, hashed, size, actual, part, index, sheet, address in db.execute(
            "SELECT ordinal,kind,substr(body,1,?),hash,bytes,length(CAST(body AS BLOB)),part,ref_index,sheet,address "
            "FROM items WHERE source=? ORDER BY ordinal",
            (maximum + 1, key),
        ):
            tick()
            seen += 1
            if (
                ordinal != seen
                or actual + 1 != size
                or size > maximum
                or len(raw.encode()) + 1 != size
                or digest(raw) != hashed
            ):
                raise ValueError("Spreadsheet item hash/position corrupt")
            value = decode(raw)
            location = {"file": key, "item": ordinal, "kind": kind, "part": part}
            if sheet is not None:
                location["sheet"] = sheet
            if index is not None:
                location["component_index"] = index
            if (
                set(value) != {"_source", "record"}
                or value["_source"] != location
                or not isinstance(value["record"], dict)
            ):
                raise ValueError("Spreadsheet item provenance corrupt")
            if kind == "cell":
                record = value["record"]
                try:
                    position = coordinate(address)
                except (SpreadsheetProblem, TypeError) as exc:
                    raise ValueError("Spreadsheet cell coordinate corrupt") from exc
                if (
                    sheet is None
                    or sheet < 1
                    or record.get("address") != address
                    or position != (record.get("row"), record.get("column"))
                ):
                    raise ValueError("Spreadsheet cell provenance corrupt")
                cell_ordinal += 1
                yield cell_ordinal, hashed
            chain = digest(chain + hashed)
        if seen != saved or chain != expected_chain:
            raise ValueError("Spreadsheet item count/chain corrupt")
