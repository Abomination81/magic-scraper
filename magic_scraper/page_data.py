"""Recognize published series and pagination envelopes without walking arbitrary JSON fields."""

import re
from urllib.parse import parse_qs, urlsplit

from .recipes import query_set, pointer
from .urls import safe_url, normalize_url


def quantity(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,12}", value):
        return int(value)
    return None


def api_pagination_hints(data) -> dict:
    if not isinstance(data, dict):
        return {}
    hints: dict = {}
    links = data.get("links") if isinstance(data.get("links"), dict) else {}
    next_val = data.get("next") or data.get("next_url") or links.get("next")
    if isinstance(next_val, dict):
        next_val = next_val.get("href")
    if isinstance(next_val, str) and next_val.startswith(("http://", "https://", "/", "?", "./", "../")):
        hints["next_url"] = safe_url(next_val)
    for container in (data, data.get("pagination"), data.get("meta"), data.get("pageInfo")):
        if not isinstance(container, dict):
            continue
        for key in ("has_next", "hasNext", "has_more", "hasMore", "hasNextPage"):
            if container.get(key) is True:
                hints["has_next"] = True
        page_no = container.get("page")
        total_pages = container.get("pages", container.get("total_pages"))
        if type(page_no) is int and type(total_pages) is int and 1 <= page_no < total_pages:
            hints["has_next"] = True
    return hints


def next_numbered_url(url: str) -> str:
    values = parse_qs(urlsplit(url).query, keep_blank_values=True).get("page", [])
    number = quantity(values[0]) if len(values) == 1 else None
    return query_set(url, "page", number + 1) if number is not None else ""


def envelope(data, path, rows, page, url):
    if not isinstance(data, dict) or path is None:
        return
    # Some catalogs report a row count without offering any continuation mechanism.
    # Avoid treating unrelated amounts (e.g. an order total) as a record count.
    if path in ("/items", "/rows", "/records", "/results", "/data", "/products"):
        sources = [data.get("pagination"), data.get("meta")]
        if data.keys() <= {
            path[1:],
            "total",
            "next",
            "next_url",
            "links",
            "page",
            "pages",
            "has_more",
            "has_next",
            "meta",
            "pagination",
            "limit",
            "offset",
        }:
            sources.append(data)
        for source in sources:
            if isinstance(source, dict) and (total := quantity(source.get("total"))) is not None:
                entry = page.sections.setdefault(
                    "pagination", [dict(source="reported_total", rows=len(rows))]
                )[0]
                if entry.get("total") is None:
                    entry["total"] = total
                break
    if not rows:
        if not page.next_url and api_pagination_hints(data).get("has_next"):
            page.warnings.append("unresolved_pagination")
        return
    query = parse_qs(urlsplit(url).query, keep_blank_values=True)

    def arg(key, default):
        values = query.get(key, [str(default)])
        return quantity(values[0]) if len(values) == 1 else None

    def step(kind, current, size, total, key, unit=1, start=1):
        if None in (current, size, total) or current < start or not size:
            return
        pages = (total + size - 1) // size
        pos = current if start else current // size + 1
        offset = (current - 1) * size if start else current
        page.sections["pagination"] = [
            dict(source=kind, page=pos, pages=pages, offset=offset, rows=len(rows), total=total)
        ]
        if arg(key, start) != current:
            page.next_url = ""
            page.warnings.append("page_number_mismatch")
        elif len(rows) < size and offset + len(rows) < total:
            page.warnings.append("short_api_page")
        elif offset + len(rows) < total and not page.next_url:
            page.next_url = query_set(url, key, current + unit)

    meta = data.get("meta")
    message = data.get("message")
    result = data.get("result")
    pagination = data.get("pagination")
    if path == "/results" and isinstance(meta, dict) and "per_page" in meta and "cursor" not in query:
        step(
            "results",
            quantity(meta.get("page")),
            quantity(meta.get("per_page")),
            quantity(meta.get("count")),
            "page",
        )
    elif (
        path == "/response/docs"
        and isinstance(data.get("response"), dict)
        and "page" in query
        and "rows" in query
    ):
        response = data["response"]
        offset = quantity(response.get("start"))
        size = arg("rows", 0)
        if offset is not None and size:
            if offset % size:
                page.warnings.append("page_number_mismatch")
                page.next_url = ""
            else:
                step("catalog", 1 + offset // size, size, quantity(response.get("numFound")), "page")
    elif (
        path == "/message/items"
        and isinstance(message, dict)
        and isinstance(message.get("query"), dict)
        and "cursor" not in query
    ):
        size = quantity(message.get("items-per-page"))
        step(
            "offset",
            quantity(message["query"].get("start-index")),
            size,
            quantity(message.get("total-results")),
            "offset",
            unit=size,
            start=0,
        )
    elif (
        path == "/result/results"
        and isinstance(result, dict)
        and data.get("success") is True
        and "rows" in query
    ):
        size = arg("rows", 0)
        step("ckan", arg("start", 0), size, quantity(result.get("count")), "start", unit=size, start=0)
    elif path == "/resultList/result" and isinstance(data.get("nextCursorMark"), str):
        token = data["nextCursorMark"]
        total = quantity(data.get("hitCount"))
        page.sections["pagination"] = [dict(source="cursor", total=total, rows=len(rows))]
        if (
            token
            and len(token) <= 3000
            and [token] != query.get("cursorMark")
            and (total is None or total > len(rows))
        ):
            page.next_url = query_set(url, "cursorMark", token)
    elif path == "/data" and isinstance(pagination, dict) and "current_page" in pagination:
        step(
            "page",
            quantity(pagination.get("current_page")),
            quantity(pagination.get("limit")),
            quantity(pagination.get("total")),
            "page",
        )
    elif path == "/data" and "page_size" in data and "page" in data:
        step("page", quantity(data["page"]), quantity(data["page_size"]), quantity(data.get("total")), "page")
    elif path == "/data" and isinstance(meta, dict) and "total-count" in meta and "page[size]" in query:
        step(
            "page",
            arg("page[number]", 1),
            arg("page[size]", 0),
            quantity(meta["total-count"]),
            "page[number]",
        )
    elif path == "/results" and isinstance(pagination, dict) and "perpage" in pagination:
        step(
            "page",
            quantity(pagination.get("current")),
            quantity(pagination.get("perpage")),
            quantity(pagination.get("of")),
            "sp",
        )
    elif path == "/items" and isinstance(meta, dict) and ("limit" in meta or "_limit" in query):
        entry = page.sections.setdefault("pagination", [{}])[0]
        entry.update(source="limited_items", requested=arg("_limit", 0), rows=len(rows))
    if not page.next_url and "page_number_mismatch" not in page.warnings:
        for key in ("/next_url", "/pagination/next_url", "/pagination/next", "/next_page"):
            nxt = pointer(data, key, None)
            if (
                not isinstance(nxt, str)
                or not nxt
                or len(nxt) > 8000
                or not nxt.startswith(("https://", "http://", "/", "?"))
            ):
                continue
            try:
                page.next_url = normalize_url(nxt, url)
                break
            except ValueError:
                continue
        if not page.next_url and api_pagination_hints(data).get("has_next"):
            if not page.warnings:
                page.next_url = next_numbered_url(url)
            if not page.next_url:
                page.warnings.append("unresolved_pagination")


def specialized(data, page):
    if not isinstance(data, dict):
        return False
    if isinstance(data.get("rates"), dict) and isinstance(data.get("base"), str) and data["rates"]:
        rates = data["rates"]
        if all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", k) and isinstance(v, dict) for k, v in rates.items()):
            page.records(
                "dated_rates",
                [
                    {"date": day, "base": data["base"], "rates": values}
                    for day, values in sorted(rates.items())
                ],
            )
            return True
    variables = data.get("variables")
    if (
        isinstance(variables, dict)
        and variables
        and all(isinstance(v, dict) and "label" in v for v in variables.values())
    ):
        page.records("variable_definitions", [dict(v, variable_key=k) for k, v in variables.items()])
        return True
    periods = {
        k: v
        for k, v in data.items()
        if k in ("months", "quarters", "years")
        and isinstance(v, list)
        and v
        and all(isinstance(r, dict) and "date" in r and "value" in r for r in v)
    }
    if periods and isinstance(data.get("description"), dict):
        page.sections.update(periods)
        period = max(periods, key=lambda k: len(periods[k]))
        page.records("series:" + period, periods[period])
        return True
    times = data.get("unix_seconds")
    series = data.get("production_types")
    if isinstance(times, list) and times and isinstance(series, list) and series:
        if any(
            not isinstance(s, dict)
            or not isinstance(s.get("name"), str)
            or not isinstance(s.get("data"), list)
            or len(s["data"]) != len(times)
            for s in series
        ):
            raise ValueError("series_length_mismatch")
        if (
            len({s["name"] for s in series}) != len(series)
            or sum(len(s["name"]) + 10 for s in series) * len(times) > 20_000_000
        ):
            raise ValueError("series_names_or_size")
        page.sections["series"] = [{"name": s["name"], "samples": len(times)} for s in series]
        page.records(
            "aligned_series",
            [
                {"unix_seconds": ts, "values": {s["name"]: s["data"][i] for s in series}}
                for i, ts in enumerate(times)
            ],
        )
        return True
    if (
        isinstance(data.get("featured_items"), list)
        and data["featured_items"]
        and data.get("results") == []
        and isinstance(data.get("content"), dict)
    ):
        page.records("featured_items", data["featured_items"])
        page.warnings.append("featured_items_only")
        return True
    return False


def reference_links(page, url):
    # Resolve public relative API resources only for fields with link semantics.
    for record in page.sections.get("records", []):
        if not isinstance(record, dict):
            continue
        for field in ("href", "detail_url"):
            value = record.get(field)
            if isinstance(value, str) and value.startswith("/") and len(value) < 4000:
                try:
                    record.setdefault(field + "_url", safe_url(normalize_url(value, url)))
                except ValueError:
                    pass
