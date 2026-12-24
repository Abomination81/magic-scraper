"""Read a public Tableau selection, distinguishing SDK chunks from workbook pagination."""

from __future__ import annotations

import asyncio
from collections import Counter
import re
from urllib.parse import urlsplit

from .page_extract import Page, absolute
from .tableau import records_from_page
from .tableau_browser import TableauApiError, TableauBrowser
from .tableau_spec import TableauQuery
from .urls import safe_url


def number(value):
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,8}", value):
        return int(value)
    return None


def page_control(state, records):
    """Require a numeric SDK parameter AND matching current page/count columns across all rows."""
    if not records:
        return {}
    params = [p for p in state["parameters"] if p["name"].casefold() in ("page", "page number")]
    if len(params) != 1:
        return {}
    param = params[0]
    current = number(param["current"]["native"])
    keys = {re.sub(r"[^a-z]", "", k.lower().removeprefix("agg(")): k for k in records[0]}
    position = keys.get("pageno") or keys.get("pagenumber")
    count = keys.get("pagecount") or keys.get("totalpages")
    total = number(records[0].get(count))
    if not position or not count or not current or not total or not 1 <= current <= total:
        return {}
    if any(number(r.get(position)) != current or number(r.get(count)) != total for r in records):
        raise ValueError("tableau_page_indicators_changed")
    return {"parameter": param["name"], "page": current, "pages": total}


def website_links(rows):
    links = []
    for index, record in enumerate(rows):
        for field, value in list(record.items()):
            if not isinstance(value, str) or not re.fullmatch(r"website|web site|url|homepage", field, re.I):
                continue
            value = value.strip()
            if re.fullmatch(r"[\w.-]+\.[a-zA-Z]{2,63}(?:/[^\s]*)?", value):
                value = "https://" + value
            url = absolute(value, "")
            if url and urlsplit(url).hostname:
                target = safe_url(url)
                record.setdefault(field + "_url", target)
                links.append(dict(url=target, kind="website", field=field, row=index))
    return links


async def selected_page(browser, query):
    await browser.call("select", query=query.model_dump())
    meta = await browser.call("open", pageSize=500)
    try:
        if (
            type(meta["total"]) is not int
            or type(meta["pages"]) is not int
            or min(meta["total"], meta["pages"]) < 0
        ):
            raise ValueError("tableau_invalid_reader_counts")
        state = meta["state"]
        page = Page("tableau", title=state["workbook"])
        records, schema = [], []
        # Large selections use the durable harvest_api reader with full second-reader replay.
        if meta["pages"]:
            data = await browser.call("page", page=0)
            schema, sdk_rows = records_from_page(data, start=0, metadata=meta)
            records = [row["values"] for row in sdk_rows]
        if len(records) > meta["total"] or (meta["pages"] <= 1 and len(records) != meta["total"]):
            raise ValueError("tableau_page_row_count_mismatch")
        if await browser.call("state") != state:
            raise ValueError("tableau_selection_changed")
        info = dict(
            source="tableau",
            sheet=state["sheet"],
            worksheet=state["worksheet"],
            selection_rows=meta["total"],
            reader_pages=meta["pages"],
            rows=len(records),
        )
        if meta["pages"] > 1:
            page.warnings.append("tableau_additional_reader_pages")
        else:
            info.update(page_control(state, records))
        page.records("tableau_summary", records)
        page.sections.update(
            pagination=[info],
            columns=schema,
            links=website_links(records),
            parameters=[
                {"name": item["name"], "value": item["current"]["native"]} for item in state["parameters"]
            ],
            filters=[{"field": item["field"], "type": item["type"]} for item in state["filters"]],
        )
        return page
    finally:
        await browser.call("release")


async def tableau_pages(discovery, query, limit):
    browser = TableauBrowser(discovery, timeout=35, mode=discovery.request.browser)
    query = query or TableauQuery()
    if query.mode != "summary":
        raise ValueError("tableau_summary_only")
    pages = []
    failure = ""
    try:
        async with asyncio.timeout(78), browser:
            for _ in range(limit):
                page = await selected_page(browser, query)
                info = page.sections["pagination"][0]
                if pages:
                    previous = pages[-1].sections["pagination"][0]
                    if (
                        info.get("page") != previous["page"] + 1
                        or info.get("pages") != previous["pages"]
                        or info.get("parameter") != previous["parameter"]
                        or page.sections["columns"] != pages[0].sections["columns"]
                    ):
                        failure = "tableau_pagination_changed"
                        break
                pages.append(page)
                if not info.get("parameter") or info["page"] >= info["pages"]:
                    break
                params = {**query.parameters, info["parameter"]: info["page"] + 1}
                if query.selection_order and info["parameter"] not in query.parameters:
                    from .tableau_spec import TableauSelectionStep

                    query = query.model_copy(
                        update={
                            "selection_order": [
                                *query.selection_order,
                                TableauSelectionStep(kind="parameter", name=info["parameter"]),
                            ]
                        }
                    )
                query = TableauQuery.model_validate({**query.model_dump(), "parameters": params})
    except TableauApiError as exc:
        failure = (
            "tableau_permission"
            if exc.permission
            else "tableau_" + re.sub(r"[^a-zA-Z0-9_-]", "_", exc.code)[:100]
        )
    except TimeoutError:
        failure = "tableau_time_limit"
    except ValueError as exc:
        failure = str(exc) if re.fullmatch(r"tableau_[a-z_]+", str(exc)) else "tableau_selection_error"
    if pages:
        if failure:
            pages[-1].warnings.append(failure)
        if browser.events:
            pages[0].warnings.append(f"tableau_blocked_requests:{len(browser.events)}")
            counts = Counter(
                (
                    urlsplit(e.get("url", "")).hostname or "",
                    e.get("blocked") or e.get("reason") or "unsupported",
                )
                for e in browser.events
            )
            pages[0].sections["diagnostics"] = [
                {"host": host, "reason": reason, "type": "tableau", "count": count}
                for (host, reason), count in counts.most_common(25)
            ]
        pages[-1].warnings.extend(browser.cleanup)
    return pages, failure
