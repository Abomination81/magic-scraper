"""Read an advertised result pager through a website's own read-only search controls."""

import asyncio
from urllib.parse import urlsplit, parse_qs
from .recipes import query_set
from .page_sources import network_datasets
from .page_extract import extract_html
from .transport import classify


def positive(value):
    if isinstance(value, str):
        value = value.replace(",", "")
        if value.isascii() and value.isdecimal() and len(value) <= 11:
            return int(value)
    return value if type(value) is int and value >= 0 else None


def pager(data):
    if not isinstance(data, dict) or not isinstance(data.get("Pager"), dict):
        return {}
    p = data["Pager"]
    page = positive(p.get("CurrentPageIndex"))
    size = positive(p.get("ItemsPerPage"))
    more = p.get("HasNextPage")
    if not page or not size or type(more) is not bool:
        return {}
    info = {"source": "search", "page": page, "page_size": size, "has_next": more}
    for obj, key in ((data, "Total"), (p, "TotalItems"), (p, "TotalItemCount"), (p, "TotalResults")):
        if (n := positive(obj.get(key))) is not None:
            info.update(total=n, pages=(n + size - 1) // size)
            break
    return {"pager": info}


def selected(page):
    return next((s for s in page.sections.get("network", []) if s.get("selected") and s.get("pager")), None)


async def search_pages(browser, first, target, selection, request, limit, responses, records):
    source = selected(first)
    if not source or source["method"] != "POST" or first.next_url:
        return []
    current = first
    info = source["pager"]
    first.sections["pagination"] = [info]
    extra = []
    deadline = asyncio.get_running_loop().time() + (40 if limit > 10 else 26)
    while info["has_next"] and len(extra) + 1 < limit:
        if asyncio.get_running_loop().time() > deadline:
            current.warnings.append("search_pagination_time_limit")
            break
        number = info["page"] + 1
        # Require a visible next button with a sequential target. Do not submit arbitrary forms.
        selector = ", ".join(
            f'button[data-page="{number}"][{key}="{label}" i]:visible'
            for key in ("aria-label", "title")
            for label in ("next", "next page", "go to next page")
        )
        phase = "button"
        try:
            button = browser.locator(selector)
            if await button.count() != 1 or not await button.is_enabled():
                current.warnings.append("search_next_unavailable")
                break
            start = len(responses)
            await button.click(timeout=4000)
            phase = "response"
            # The old document can remain network-idle while a debounced search has yet to start.
            async with asyncio.timeout(7):
                while not any(s.get("pager") and s["url"] == source["url"] for s in responses[start:]):
                    await asyncio.sleep(0.05)
            phase = "dom"
            await browser.wait_for_load_state("networkidle", timeout=6000)
            subset = [
                dict(s)
                for s in responses[start:]
                if s["url"] == source["url"]
                and s["row_path"] == source["row_path"]
                and s["method"] == source["method"]
                and "pager" in s
            ]
            if len(subset) != 1 or subset[0]["pager"]["page"] != number:
                current.warnings.append("search_pager_mismatch")
                break
            item = subset[0]
            after = item["pager"]
            if after["page_size"] != info["page_size"] or after.get("total") != info.get("total"):
                current.warnings.append("search_total_changed")
                break
            start = item["offset"]
            rows = records[start : start + item["rows"]]
            if not rows or rows == current.sections["records"]:
                current.warnings.append("search_page_not_advanced")
                break
            html = await browser.content()
            if (
                len(html.encode()) > request.max_response_bytes
                or classify(200, html, "text/html") != "accessible"
            ):
                current.warnings.append("search_page_unavailable")
                break
            url = browser.url
            if urlsplit(url).netloc != urlsplit(target).netloc:
                current.warnings.append("search_location_changed")
                break
            following = await asyncio.to_thread(extract_html, html, url, selection)
            item["offset"] = 0
            network_datasets(following, url, [item], rows)
            if not selected(following):
                current.warnings.append("search_data_not_selected")
                break
            following.observed_url = url
            # Expose a continuation only after an observed history update and a matching server page.
            old = parse_qs(urlsplit(current.observed_url or target).query)
            new = parse_qs(urlsplit(url).query)
            keys = [
                key
                for key in new
                if key.lower() in ("p", "page", "pagenumber")
                and new[key] == [str(number)]
                and old.get(key, ["1"]) == [str(number - 1)]
            ]
            if len(keys) == 1 and after["has_next"]:
                following.next_url = query_set(url, keys[0], number + 1)
            following.sections["pagination"] = [after]
            extra.append(following)
            current, info = following, after
        except Exception as exc:
            current.warnings.append(f"search_pagination_failed:{phase}:" + type(exc).__name__)
            break
    return extra
