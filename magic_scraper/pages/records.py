"""Bounded sections, stable network offsets and page metadata."""

from __future__ import annotations

from ..keychain_results import encode
from ..urls import clean, safe_url


def preview(rows, count):
    items, size = [], 0
    for row in rows[:count]:
        safe = clean(row)
        n = len(encode(safe))
        if n + size > 3800:
            if not items:
                return {"json_prefix": encode(safe)[:1200], "use_read_result": True}
            break
        items.append(safe)
        size += n
    return items


def bounded_sections(page, remaining):
    """Limit the expansion caused by repeated column names, nested selectors and relative URLs."""
    for name, rows in page.sections.items():
        for index, row in enumerate(rows):
            if remaining <= 0:
                page.sections[name] = rows[:index]
                break
            size = len(encode(row).encode()) + 1
            if size > remaining:
                page.sections[name] = rows[:index]
                remaining = 0
                break
            remaining -= size
    if remaining <= 0:
        page.warnings.append("extraction_output_limit")
    return remaining


def index_network_sections(page, previous_count, previous_rows):
    """A later page's first response must not be merged into the first page's response."""
    for source in reversed(page.sections["network"]):
        old = source["section"]
        number = int(old.removeprefix("response_")) + previous_count
        source["section"] = f"response_{number}"
        source["offset"] += previous_rows
        if old != source["section"]:
            page.sections[source["section"]] = page.sections.pop(old)


def page_report(target, obs, page, engine, sections):
    report = {
        "url": safe_url(target),
        "status_code": obs.status_code,
        "source_sha256": obs.content_hash,
        "title": page.title,
        "engine": engine,
        "kind": page.kind,
        "method": page.method,
        "warnings": page.warnings,
        "next_url": safe_url(page.next_url),
        "ranges": {
            key: {"offset": len(sections[key]), "rows": len(rows)}
            for key, rows in page.sections.items()
            if rows
        },
    }
    if page.fast_css:
        report["fast_css"] = True
    if page.empty_selector_offsets:
        report["empty_selector_rows"] = len(page.empty_selector_offsets)
        report["empty_selector_offsets"] = page.empty_selector_offsets[:100]
    return report
