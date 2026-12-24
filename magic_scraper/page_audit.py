"""Verify saved record identities across runs. Never discard the original observations."""

from bisect import bisect_right
import hashlib
import json
import math
from .keychain_results import (
    REPLY_CHARS,
    run_path,
    load_index,
    start_run,
    write_sections,
    brief,
    save_index,
    encode,
)
from .page_delta import _verified_rows, field_value, row_key
from .product_review import hold_records
from .page_sniper import populated
from .recipes import escape
from .urls import clean

MAX_AUDIT_BYTES = 48_000_000
MAX_AUDIT_ROWS = 100_000
COMPARE_SECTIONS = ("records", "pages", "record_offsets")


def strict_review(summary, sections):
    """Keep an unresolved batch available for inspection without releasing it as usable records."""
    projection = summary.get("sniper", {})
    rows = sections.get("records") or sections.get("review_records", [])
    reasons = list(summary.get("warnings", []))
    if summary["status"] != "ok" and not reasons:
        reasons.append(summary["stop"] if summary.get("stop") else "incomplete_run")
    if not rows:
        reasons.append("no_records")
    if summary.get("coverage", {}).get("browser_omissions"):
        reasons.append("browser_omissions")
    review = {"candidate_rows": len(rows)}
    if projection.get("selected_source") == "product_details":
        unsupported = [name for name, count in projection.get("source_counts", {}).items() if count < 2]
        if projection.get("conflicting_fields") or len(sections.get("product_evidence", [])) != len(rows):
            reasons.append("inconsistent_product_evidence")
        if any(k != v and not k.startswith("/") for k, v in projection["field_map"].items()):
            reasons.append("inferred_field_mapping")
        if unsupported:
            review["single_source_fields"] = unsupported
            reasons.append("insufficient_product_evidence")
    elif projection:
        inferred = projection.get("inferred_fields", [])
        if inferred:
            review["inferred_fields"] = inferred
            reasons.append("inferred_field_mapping")
        if sections.get("product_evidence") and {"sku", "price", "availability"} & set(
            projection["field_map"]
        ):
            reasons.append("alternate_product_source")
    elif sections.get("product_evidence"):
        reasons.append("unverified_product_mapping")
    review["reasons"] = sorted(set(reasons))
    review["released_rows"] = 0 if reasons else len(rows)
    review["accepted"] = not reasons
    summary["strict"] = review
    if not reasons:
        return
    if summary["status"] == "ok":
        summary["status"] = "partial"
    summary["warnings"].append("strict_review_required")
    hold_records(sections)


def _valid_identity(value):
    return (
        type(value) in (str, int, float)
        and populated(value)
        and len(str(value)) <= 4000
        and (type(value) is not float or math.isfinite(value))
    )


def audit(run_ids, keys, expected_total=None, *, compare=False):
    if not 1 <= len(run_ids) <= 100 or len(set(run_ids)) != len(run_ids):
        raise ValueError("Supply 1 to 100 distinct saved run IDs")
    if not 1 <= len(keys) <= 10 or any(not k or len(k) > 256 for k in keys):
        raise ValueError("Supply 1 to 10 field names or JSON Pointers")
    if expected_total is not None and expected_total < 0:
        raise ValueError("Expected total must be nonnegative")
    if compare:
        if len(run_ids) != 2 or len(set(keys)) != len(keys) or any(not k.strip() for k in keys):
            raise ValueError("Compare requires [reference, candidate] and distinct nonblank keys")
        if len(encode([keys, expected_total])) > REPLY_CHARS // 3:
            raise ValueError("Comparison fields exceed the reply budget")
        return _compare(run_ids, keys, expected_total)
    size = rows = 0
    unique, positions, duplicates, sources = [], {}, [], []
    origins = set()
    for rid in run_ids:
        root = run_path(rid)
        index = load_index(root)
        receipt = index["sections"].get("records")
        if not receipt:
            raise ValueError("A saved run has no records")
        size += receipt["bytes"]
        rows += receipt["rows"]
        if size > MAX_AUDIT_BYTES or rows > MAX_AUDIT_ROWS:
            raise ValueError("Use reconcile_datasets for larger collections")
        before = len(unique)
        origins.add(index.get("url", ""))
        for offset, row in enumerate(_verified_rows(root, receipt)):
            if not isinstance(row, dict):
                raise ValueError("Expected JSON objects")
            values = [field_value(row, key) for key in keys]
            if not all(_valid_identity(value) for value in values):
                raise ValueError("Identity must be present and scalar in every record")
            mark = hashlib.sha256(encode(values).encode()).digest()
            if mark in positions:
                pos, other, original = positions[mark]
                duplicates.append(
                    dict(
                        run_id=rid,
                        offset=offset,
                        first_run=other,
                        first_offset=original,
                        record_offset=pos,
                        changed=row != unique[pos],
                    )
                )
            else:
                positions[mark] = (len(unique), rid, offset)
                unique.append(row)
        sources.append(
            dict(
                run_id=rid,
                rows=receipt["rows"],
                added=len(unique) - before,
                sha256=receipt["sha256"],
                offset=before,
            )
        )
    changed = sum(d["changed"] for d in duplicates)
    matched = None if expected_total is None else len(unique) == expected_total
    status = "partial" if changed or matched is False else "ok"
    summary = dict(
        status=status,
        identity_fields=keys,
        observed_rows=rows,
        unique_rows=len(unique),
        duplicate_rows=len(duplicates),
        changed_duplicates=changed,
        expected_total=expected_total,
        count_matches=matched,
        whole_site_complete=False,
        requests=0,
        selection="first occurrence by supplied run order",
    )
    if len(origins) == 1 and "" not in origins:
        summary["url"] = origins.pop()
    root = start_run()
    return brief(
        save_index(
            root, summary, write_sections(root, dict(records=unique, sources=sources, duplicates=duplicates))
        )
    )


def _page_ranges(root, sections):
    count = sections["records"]["rows"]
    if "pages" not in sections:
        yield None, {}, 0, count
        return

    # A page may have no records. Never extend the preceding page over a gap.
    offset = 0
    for number, page in enumerate(_verified_rows(root, sections["pages"]), 1):
        ranges = page["ranges"]
        if "records" not in ranges:
            continue
        start, rows = ranges["records"]["offset"], ranges["records"]["rows"]
        if (
            type(start) is not int
            or start != offset
            or type(rows) is not int
            or not 0 <= rows <= count - offset
        ):
            raise ValueError("Invalid saved page ranges")
        yield number, ranges, start, rows
        offset += rows
    if offset != count:
        raise ValueError("Saved page ranges do not cover records")


def _locations(root, index):
    sections = index["sections"]
    projection = index.get("sniper", {})
    source = projection.get("source_section")
    offsets = None
    if "record_offsets" in sections:
        if sections["record_offsets"]["rows"] != sections["records"]["rows"]:
            raise ValueError("Projection offsets do not match records")
        offsets = list(_verified_rows(root, sections["record_offsets"]))
        previous = -1
        for offset in offsets:
            if type(offset) is not int or offset <= previous:
                raise ValueError("Invalid projection offsets")
            previous = offset
        if "source_rows" in projection and offsets[-1] >= projection["source_rows"]:
            raise ValueError("Projection exceeds its source")
    elif projection.get("excluded_rows"):
        raise ValueError("Missing projection offsets")

    for page, ranges, start, rows in _page_ranges(root, sections):
        for offset in range(start, start + rows):
            location = dict(
                run_id=root.name, offset=offset, page=page, page_offset=offset - start if page else None
            )
            if offsets is not None:
                location["source_offset"] = offsets[offset]
                if source:
                    location["source_section"] = source
                if page and source:
                    raw = ranges[source]
                    local = offsets[offset] - raw["offset"]
                    if not 0 <= local < raw["rows"]:
                        raise ValueError("Projection offset points to a different page")
                    location["source_page_offset"] = local
            yield location


def _projection_fields(projection, keys):
    """A pointer to a projected column shares that column's mapping and uncertainty."""
    names = projection.get("field_map", {}).keys() | projection.get("field_pointers", {}).keys()
    for key in keys:
        if key not in names and key.startswith("/") and key.count("/") == 1:
            yield key[1:].replace("~1", "/").replace("~0", "~")
        else:
            yield key


def _input_warnings(index, keys):
    warnings = []
    coverage = index.get("coverage", {})
    projection = index.get("sniper", {})
    for field, section in (("observed_rows", "records"), ("observed_pages", "pages")):
        if field in coverage and coverage[field] != index["sections"].get(section, {}).get("rows"):
            raise ValueError("Observed count differs from receipt")
    if (
        index.get("status") != "ok"
        or "continuation" in index
        or coverage.get("more_pages")
        or coverage.get("browser_omissions")
        or coverage.get("advertised_count_matches") is False
        or coverage.get("count_matches") is False
        or projection.get("excluded_rows")
    ):
        warnings.append("incomplete_input")
    if projection.get("ambiguous_sources") or any(
        key in projection.get(flag, {})
        for key in _projection_fields(projection, keys)
        for flag in ("ambiguous_fields", "missing_fields", "type_mismatches", "conflicting_fields")
    ):
        warnings.append("uncertain_field_mapping")
    return warnings


def _identity_paths(index, keys):
    """Check the requested fields only. Other columns can differ across a listing and an export."""
    projection = index.get("sniper", {})
    pointers = projection.get("field_pointers", {})
    mapping = projection.get("field_map", {})
    paths = []
    for original, key in zip(keys, _projection_fields(projection, keys)):
        if key in pointers:
            paths.append(pointers[key])
        elif key in mapping:
            paths.append("/" + escape(mapping[key]))
        else:
            paths.append(original if original.startswith("/") else "/" + escape(original))
    return paths


def _index_ids(root, index, keys, expected_total, sections):
    receipts = index["sections"]
    rows = receipts["records"]["rows"]
    positions, types = {}, set()
    duplicate_rows = missing_keys = 0
    records = _verified_rows(root, receipts["records"])
    for row, location in zip(records, _locations(root, index), strict=True):
        values = [field_value(row, key) for key in keys]
        invalid = [key for key, value in zip(keys, values) if not _valid_identity(value)]
        if invalid:
            missing_keys += 1
            sections["missing_keys"].append(dict(location, invalid_fields=invalid))
            continue
        # JSON encoding preserves scalar types, tuple boundaries and leading zeros.
        identity = encode(values)
        types.add(tuple(map(type, values)))
        if identity in positions:
            duplicate_rows += 1
            sections["duplicates"].append(dict(location, identity=values, first=positions[identity]))
        else:
            positions[identity] = location

    warnings = _input_warnings(index, keys)
    if missing_keys:
        warnings.append("missing_keys")
    if duplicate_rows:
        warnings.append("duplicate_keys")
    matches = None if expected_total is None else len(positions) == expected_total
    if matches is False:
        warnings.append("expected_count_mismatch")
    source = dict(
        run_id=root.name,
        rows=rows,
        unique_rows=len(positions),
        duplicate_rows=duplicate_rows,
        missing_keys=missing_keys,
        count_matches=matches,
        warnings=warnings,
        sha256={name: receipts[name]["sha256"] for name in COMPARE_SECTIONS if name in receipts},
    )
    return positions, types, source


def _compare(run_ids, keys, expected_total):
    inputs = []
    size = rows = 0
    for rid in run_ids:
        root = run_path(rid)
        index = load_index(root)
        receipts = index["sections"]
        if (
            index["run_id"] != rid
            or index.get("strict", {}).get("accepted") is False
            or not receipts.get("records")
        ):
            raise ValueError("Compare requires two saved runs with released records")
        rows += receipts["records"]["rows"]
        for name in COMPARE_SECTIONS:
            if name in receipts:
                receipt = receipts[name]
                if not 0 < receipt["rows"] <= MAX_AUDIT_ROWS or receipt["bytes"] <= 0:
                    raise ValueError("Invalid or oversized comparison section")
                size += receipt["bytes"]
        inputs.append((root, index))
    if size > MAX_AUDIT_BYTES or rows > MAX_AUDIT_ROWS:
        raise ValueError("Use reconcile_datasets for larger collections")

    sections = dict(duplicates=[], missing_keys=[])
    (left, left_types, reference), (right, right_types, candidate) = [
        _index_ids(root, index, keys, expected_total, sections) for root, index in inputs
    ]
    warnings = sorted(set(reference["warnings"] + candidate["warnings"]))
    first, second = (index for _, index in inputs)
    shared = missing = extra = ids_match = None
    if not left or not right:
        warnings.append("no_usable_ids")
    elif _identity_paths(first, keys) != _identity_paths(second, keys):
        warnings.append("field_mapping_changed")
    elif any(k in first and k in second and first[k] != second[k] for k in ("catalog", "query")):
        warnings.append("source_query_changed")
    elif "uncertain_field_mapping" not in warnings:
        if left_types != right_types:
            warnings.append("identity_types_differ")
        for name, source, other in (("missing_ids", left, right), ("extra_ids", right, left)):
            sections[name] = [
                dict(location, identity=json.loads(identity))
                for identity, location in source.items()
                if identity not in other
            ]
        missing, extra = len(sections["missing_ids"]), len(sections["extra_ids"])
        shared = len(left) - missing
        if not warnings:
            ids_match = not (missing or extra)
        if missing or extra:
            warnings.append("identity_mismatch")

    summary = dict(
        mode="compare",
        status="partial" if warnings else "ok",
        warnings=warnings,
        scope="observed_ids_only",
        whole_site_complete=False,
        requests=0,
        identity_fields=keys,
        reference=reference,
        candidate=candidate,
        expected_total=expected_total,
        same_row_count=reference["rows"] == candidate["rows"],
        shared_ids=shared,
        missing_ids=missing,
        extra_ids=extra,
        ids_match=ids_match,
    )
    root = start_run()
    result = brief(save_index(root, summary, write_sections(root, sections)))
    for name in ("missing_ids", "extra_ids"):
        sample = sections.get(name, [])[:5]
        if sample and len(encode(sample)) <= REPLY_CHARS // 5:
            result.setdefault("preview", {})[name] = sample
    return result


def _record_checks(rows, pages, field, required, sections, result):
    seen, pairs, issues = {}, set(), []
    missing = dict.fromkeys(required, 0)
    missing_keys = duplicates = issue_count = 0
    regions = [
        (p["ranges"]["records"]["offset"], n) for n, p in enumerate(pages, 1) if "records" in p["ranges"]
    ]

    def page_number(offset):
        i = bisect_right(regions, (offset, len(pages))) - 1
        return regions[i][1] if i >= 0 else None

    for offset, row in enumerate(rows):
        row = clean(row)
        issue = {}
        absent = [name for name in missing if not populated(field_value(row, name))]
        if absent:
            for name in absent:
                missing[name] += 1
            issue["missing_fields"] = absent
        if field:
            key = row_key(row, field)
            if key is None:
                missing_keys += 1
                issue["missing_key"] = True
            elif key in seen:
                duplicates += 1
                first = seen[key]
                issue["first_offset"] = first
                issue["first_page"] = page_number(first)
                pairs.add((issue["first_page"], page_number(offset)))
            else:
                seen[key] = offset
        if issue:
            issue_count += 1
            if len(issues) < 100:
                issues.append(dict(offset=offset, page=page_number(offset), **issue))
    if field:
        result.update(
            identity_field=field, unique_rows=len(seen), duplicate_rows=duplicates, missing_keys=missing_keys
        )
    if pairs:
        result["overlapping_pages"] = sorted(pairs)[:20]
    if missing:
        result["missing_fields"] = missing
    if issues:
        sections["record_issues"] = issues
        result.update(issue_rows=issue_count, issues_truncated=issue_count > len(issues))


def coverage(summary, sections, *, key_field="", expected_total=None, required_fields=None):
    pages = sections["pages"]
    rows = sections.get("records", [])
    info = summary.get("pagination", {})
    result = {
        "observed_rows": len(rows),
        "observed_pages": len(pages),
        "more_pages": "continuation" in summary
        or summary["stop"]
        in (
            "page_limit",
            "interactive_pagination",
            "unresolved_pagination",
            "tableau_incomplete",
            "tableau_reader_limit",
        ),
        "browser_omissions": sum(item["count"] for item in sections.get("diagnostics", [])),
    }

    def warn(code):
        if code not in summary["warnings"]:
            summary["warnings"].append(code)
        if summary["status"] == "ok":
            summary["status"] = "partial"

    source = info.get("source")
    empty = sum(p.get("empty_selector_rows", 0) for p in pages)
    if empty:
        result["empty_selector_rows"] = empty
        warn("empty_selector_rows")
    totals = [
        p["total"]
        for p in sections.get("pagination", [])
        if p.get("source") != "tableau" and type(p.get("total")) is int and p["total"] >= 0
    ]
    distinct_totals = list(dict.fromkeys(totals))
    if source == "tableau":
        result.update(scope="selected_dashboard", selection_rows=info["selection_rows"])
    if len(distinct_totals) > 1:
        result["advertised_totals"] = distinct_totals
        warn("advertised_total_changed")

    # Infer IDs only where a paginated response has a consistent scalar identity column.
    if (
        not key_field
        and rows
        and (source == "search" or (len(pages) > 1 and totals and all(p["kind"] == "json" for p in pages)))
    ):
        for name in ("DocumentID", "id", "ID"):
            if all(isinstance(r, dict) and type(r.get(name)) in (int, str) and r[name] != "" for r in rows):
                key_field = name
                result["identity_inferred"] = True
                break
    if key_field or required_fields:
        _record_checks(rows, pages, key_field, required_fields or [], sections, result)
        if result.get("duplicate_rows"):
            warn("repeated_search_ids" if source == "search" else "duplicate_record_keys")
        if result.get("missing_keys"):
            warn("missing_record_keys")
        if any(result.get("missing_fields", {}).values()) or (required_fields and not rows):
            warn("required_fields_missing")

    count = result.get("unique_rows", len(rows))
    if totals:
        result.update(
            advertised_rows=totals[-1],
            rows_outside_sample=max(0, totals[-1] - count),
            advertised_count_matches=count == totals[-1],
        )
        if count != totals[-1] and not result["more_pages"]:
            warn("advertised_count_mismatch")
    if expected_total is not None:
        result.update(expected_total=expected_total, count_matches=count == expected_total)
        if count != expected_total:
            warn("expected_count_mismatch")
    projection = summary.get("sniper", {})
    for flag in (
        "ambiguous_fields",
        "ambiguous_sources",
        "type_mismatches",
        "columns_truncated",
        "conflicting_fields",
    ):
        if projection.get(flag):
            warn(flag)
    if projection.get("excluded_rows"):
        warn("projection_excluded_rows")
    if summary.get("sniper", {}).get("missing_fields"):
        warn("requested_fields_unmatched")
    return result
