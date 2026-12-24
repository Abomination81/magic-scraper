"""DataTables pagination within an existing browser context."""

from __future__ import annotations

import asyncio
import hashlib
from collections import Counter

from ..keychain_results import encode
from ..page_extract import extract_html
from ..transport import classify


async def grid_pages(browser_page, first, target, selection, request, limit):
    """Page a declared read-only DataTable in its original context, keeping verified snapshots."""
    grid = (first.sections.get("pagination") or [{}])[0]
    if grid.get("source") != "datatables" or first.method != "table" or not first.sections.get("records"):
        return []
    selector = grid["selector"]
    table = browser_page.locator(selector)
    next_button = browser_page.locator(
        f"{selector}_paginate li.next:not(.disabled) a, {selector}_paginate a.next:not(.disabled), "
        f"{selector}_wrapper .dt-paging button.next:not(:disabled)"
    )
    extra = []
    # Prefer an advertised page size that fits the entire grid inside the caller's page budget.
    # Never synthesize Ajax parameters or request an unbounded "All" option.
    if limit > 1 and grid["total"] > len(first.sections["records"]) * limit:
        picker = browser_page.locator(f"{selector}_length select, {selector}_wrapper .dt-length select")
        if await picker.count() == 1 and await picker.is_visible():
            try:
                choices = await picker.locator("option").evaluate_all("xs => xs.map(x=>x.value)")
                sizes = [
                    int(v)
                    for v in choices
                    if v.isdecimal() and 0 < int(v) <= 100 and int(v) * limit >= grid["total"]
                ]
                if sizes:
                    size = min(sizes)
                    await picker.select_option(value=str(size), timeout=2500)
                    await browser_page.wait_for_function(
                        "([s,n])=>document.querySelectorAll(s+' tbody tr').length===n",
                        arg=[selector, min(size, grid["total"])],
                        timeout=6000,
                    )
                    html = await browser_page.content()
                    if len(html.encode()) > request.max_response_bytes:
                        raise ValueError("rendered_dom_limit")
                    resized = await asyncio.to_thread(extract_html, html, target, selection)
                    rows = resized.sections.get("records", [])
                    original = first.sections["records"]
                    # Tied sort keys can reorder at a larger page size. Require every original row and multiplicity.
                    if len(rows) != min(size, grid["total"]) or not Counter(map(encode, original)) <= Counter(
                        map(encode, rows)
                    ):
                        first.warnings.append("grid_resize_mismatch")
                        return []
                    first.sections = resized.sections
                    first.warnings = resized.warnings
                    first.sections["pagination"] = [grid]
            except Exception as exc:
                first.warnings.append("grid_resize_failed:" + type(exc).__name__)
                return []
    current = first
    total = grid["total"]
    consumed = len(first.sections["records"])
    grid["offset"] = 0
    first.next_url = ""
    seen = {hashlib.sha256(encode(first.sections["records"]).encode()).digest()}
    deadline = asyncio.get_running_loop().time() + 25
    while consumed < total and len(extra) + 1 < limit:
        if asyncio.get_running_loop().time() >= deadline:
            current.warnings.append("grid_time_limit")
            break
        try:
            if await next_button.count() != 1 or not await next_button.is_visible():
                current.warnings.append("grid_next_unavailable")
                break
            before = await table.locator("tbody").inner_text(timeout=1500)
            await next_button.click(timeout=2500)
            await browser_page.wait_for_function(
                """([selector, old]) => {
                    const body = document.querySelector(selector + ' tbody');
                    return body && body.innerText !== old && body.rows.length &&
                        !body.querySelector('.dataTables_empty,.dt-empty');
                }""",
                arg=[selector, before],
                timeout=5000,
            )
            html = await browser_page.content()
            if (
                len(html.encode()) > request.max_response_bytes
                or classify(200, html, "text/html") != "accessible"
            ):
                current.warnings.append("grid_page_unavailable")
                break
            following = await asyncio.to_thread(extract_html, html, target, selection)
            records = following.sections.get("records")
            mark = hashlib.sha256(encode(records).encode()).digest()
            if not records or mark in seen:
                current.warnings.append("grid_page_not_advanced")
                break
            if consumed + len(records) > total:
                current.warnings.append("grid_count_changed")
                break
            seen.add(mark)
            following.sections["pagination"] = [dict(grid, offset=consumed)]
            following.next_url = ""
            consumed += len(records)
            extra.append(following)
            current = following
        except Exception as exc:
            current.warnings.append("grid_page_failed:" + type(exc).__name__)
            break
    return extra
