"""Incremental delta comparison against a prior saved scrape run."""

from __future__ import annotations

from typing import Any

from .keychain_results import (
    MAX_LINE,
    _decode_saved_row,
    _positioned_reader,
    _section_path,
    load_index,
    run_path,
)
from .page_sniper import populated
from .recipes import canonical, pointer
from .urls import clean


def field_value(row: Any, key_field: str) -> Any:
    if not isinstance(row, dict):
        return None
    if key_field in row:
        return row[key_field]
    return pointer(row, key_field, None) if key_field.startswith("/") else None


def row_key(row: Any, key_field: str) -> str | None:
    val = field_value(row, key_field)
    if not populated(val):
        return None
    return canonical(val) if isinstance(val, (dict, list)) else str(val)


def _verified_rows(root, receipt):
    """Read the same stream that was verified, including its row count and final file version."""
    path = _section_path(root, receipt)
    with _positioned_reader(path, receipt, 0, verify_full=True) as (stream, _):
        for offset in range(receipt["rows"]):
            raw = stream.readline(MAX_LINE + 1)
            if not raw or len(raw) > MAX_LINE:
                raise ValueError(f"Missing or oversized row in saved result at offset {offset}")
            yield _decode_saved_row(raw, offset)


def _load_prior_records(since_run: str) -> tuple[list[Any], bool, dict]:
    root = run_path(since_run)
    index = load_index(root)
    if index.get("strict", {}).get("accepted") is False:
        return [], False, {"strict_review_required": True}
    receipt = index.get("sections", {}).get("records")
    if not receipt:
        return [], False, index.get("sniper", {})
    rows = list(_verified_rows(root, receipt))
    return rows, index.get("status", "ok") == "ok", index.get("sniper", {})


def compute_delta(
    current_rows: list[Any],
    since_run: str,
    key_field: str,
    *,
    current_complete: bool = True,
    projection: dict | None = None,
) -> tuple[dict[str, Any], dict[str, list[Any]]]:
    if not key_field or len(key_field) > 256:
        raise ValueError("key_field (1–256 chars) is required when since_run is set")
    prior_rows, prior_complete, prior_projection = _load_prior_records(since_run)
    summary: dict[str, Any] = {"since_run": since_run, "key_field": key_field}
    projection = projection or {}
    for source, info in (("prior", prior_projection), ("current", projection)):
        if any(
            info.get(k)
            for k in (
                "ambiguous_fields",
                "ambiguous_sources",
                "missing_fields",
                "type_mismatches",
                "columns_truncated",
                "conflicting_fields",
                "strict_review_required",
                "identity_issue",
            )
        ):
            return dict(summary, status="unavailable", reason="uncertain_field_mapping", source=source), {}
    if prior_projection.get("field_map") != projection.get("field_map") or (
        "field_pointers" in prior_projection
        and prior_projection["field_pointers"] != projection.get("field_pointers")
    ):
        return dict(summary, status="unavailable", reason="field_mapping_changed"), {}
    prior_map: dict[str, tuple[str, Any]] = {}
    curr_map: dict[str, tuple[str, Any]] = {}
    for source, rows, index in (("prior", prior_rows, prior_map), ("current", current_rows, curr_map)):
        for row in rows:
            safe_row = row if source == "prior" else clean(row)
            k = row_key(safe_row, key_field)
            if k is None or k in index:
                reason = "duplicate_key" if k in index else "missing_key"
                return dict(summary, status="unavailable", reason=reason, source=source), {}
            index[k] = (canonical(safe_row), safe_row)

    added: list[Any] = []
    changed: list[dict[str, Any]] = []
    removed: list[Any] = []
    unchanged = 0

    for k, (sig, row) in curr_map.items():
        if k not in prior_map:
            if prior_complete:
                added.append(row)
        elif prior_map[k][0] != sig:
            changed.append({"identity": k, "before": prior_map[k][1], "after": row})
        else:
            unchanged += 1

    if current_complete:
        removed = [row for k, (_, row) in prior_map.items() if k not in curr_map]

    summary.update(
        added=len(added) if prior_complete else None,
        changed=len(changed),
        removed=len(removed) if current_complete else None,
        unchanged=unchanged,
    )
    if not current_complete or not prior_complete:
        summary.update(status="partial", reason="incomplete_input")
    extra_sections: dict[str, list[Any]] = {}
    if added:
        extra_sections["added_records"] = added
    if changed:
        extra_sections["changed_records"] = changed
    if removed:
        extra_sections["removed_records"] = removed
    return summary, extra_sections
