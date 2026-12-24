"""Expose published data sources without exporting an application's entire state."""

import json
import re
from urllib.parse import urljoin, urlsplit

from .socrata_spec import endpoint
from .recipes import escape
from .urls import normalize_url, safe_url, origin


def dataset_sources(soup, url, page):
    for item in page.sections.get("json_ld", []):
        if not isinstance(item, dict) or item.get("@type") != "Dataset":
            continue
        dist = item.get("distribution", [])
        for entry in dist if isinstance(dist, list) else [dist]:
            if not isinstance(entry, dict) or not isinstance(entry.get("contentUrl"), str):
                continue
            try:
                target = normalize_url(entry["contentUrl"], url)
            except ValueError:
                continue
            page.sections.setdefault("downloads", []).append(
                {"url": safe_url(target), "format": entry.get("encodingFormat", ""), "source": "json_ld"}
            )
    for script in soup.find_all("script", limit=300):
        value = script.string or ""
        match = re.match(
            r"\s*(?:(?:var|let|const)\s+|window\.)(?:initialState|__INITIAL_STATE__)\s*=\s*(?=\{)", value
        )
        if not match or len(value) > 2_000_000:
            continue
        try:
            obj, _ = json.JSONDecoder().raw_decode(value, match.end())
            view = obj.get("view")
            if not isinstance(view, dict) or view.get("isPrivate") is not False:
                continue
            resource = view.get("resourceUrl")
            if not isinstance(resource, str) or not resource:
                continue
            target = normalize_url(resource, url)
            if (
                origin(target) != origin(url)
                or endpoint(target) != ("2.1", view.get("id"))
                or urlsplit(target).query
                or not isinstance(view.get("columns"), list)
            ):
                continue
            columns = [
                {"field": c["fieldName"], "label": c.get("name", ""), "type": c.get("dataTypeName", "")}
                for c in view["columns"]
                if isinstance(c, dict) and isinstance(c.get("fieldName"), str)
            ]
            if columns:
                page.sections["datasets"] = [
                    {
                        "adapter": "socrata",
                        "url": safe_url(target),
                        "columns": len(columns),
                        "source": "published_view",
                    }
                ]
                page.sections["columns"] = columns
                return
        except (ValueError, RecursionError):
            continue


def datatable(soup):
    """Recognize declared server-side DataTables without treating arbitrary inline JS as configuration."""
    for tag in soup.select('script[type="application/json"]')[:100]:
        text = tag.string or ""
        if '"datatables"' not in text or len(text) > 500_000:
            continue
        try:
            value = json.loads(text)
        except (ValueError, RecursionError):
            continue
        tables = value.get("datatables") if isinstance(value, dict) else None
        if not isinstance(tables, dict):
            continue
        for config in tables.values():
            if not isinstance(config, dict) or config.get("serverSide") is not True:
                continue
            ajax = config.get("ajax")
            selector = config.get("datatable_selector")
            if (
                not isinstance(ajax, dict)
                or ajax.get("type", "GET") != "GET"
                or not isinstance(selector, str)
                or not re.fullmatch(r"#[A-Za-z][\w-]{0,119}", selector)
                or not soup.find("table", id=selector[1:])
            ):
                continue
            total = config.get("deferLoading")
            if type(total) is int and total > 0:
                return {
                    "selector": selector,
                    "total": total,
                    "source": "datatables",
                    "export": config.get("exportUrl", ""),
                }
    return None


PRIMARY_COLLECTION_KEYS = frozenset(
    {
        "items",
        "results",
        "records",
        "rows",
        "jobs",
        "listings",
        "data",
        "entries",
        "features",
        "hits",
        "nodes",
        "edges",
        "products",
        "documents",
        "articles",
        "events",
    }
)

AUXILIARY_COLLECTION_KEYS = frozenset(
    {
        "facets",
        "filters",
        "aggregations",
        "buckets",
        "columns",
        "fields",
        "headers",
        "errors",
        "warnings",
        "messages",
        "nav",
        "navigation",
        "menu",
        "breadcrumbs",
        "locales",
        "translations",
        "i18n",
        "config",
        "flags",
        "permissions",
    }
)

WRAPPER_OBJECT_KEYS = ("data", "result", "payload", "response")


def relevant(name, context):
    word = name.lower()
    return len(word) >= 3 and any(
        t == word or (len(word) >= 4 and t.endswith(word)) for t in re.findall(r"[a-z0-9]+", context.lower())
    )


def _array_richness(rows: list[dict]) -> float:
    sample = rows[:25]
    avg_keys = sum(len(r) for r in sample) / len(sample) if sample else 1.0
    return len(rows) * max(1.0, avg_keys)


def _iter_candidate_arrays(data: dict):
    for key, value in data.items():
        if isinstance(value, list) and value and all(isinstance(r, dict) for r in value):
            yield "/" + escape(key), key, value
        elif key.lower() in WRAPPER_OBJECT_KEYS and isinstance(value, dict):
            prefix = "/" + escape(key)
            for inner_key, inner_val in value.items():
                if isinstance(inner_val, list) and inner_val and all(isinstance(r, dict) for r in inner_val):
                    yield f"{prefix}/{escape(inner_key)}", inner_key, inner_val


def contextual_array(data, context):
    """A search response can include hundreds of facet options alongside the actual matches."""
    if not isinstance(data, dict):
        return None, []
    contextual = []
    primary = []
    for path, key, rows in _iter_candidate_arrays(data):
        low = key.lower()
        if low in AUXILIARY_COLLECTION_KEYS:
            continue
        if relevant(key, context):
            contextual.append((path, rows))
        elif low in PRIMARY_COLLECTION_KEYS:
            primary.append((path, rows))
    if len(contextual) == 1:
        return contextual[0]
    pool = contextual or primary
    if len(pool) == 1:
        return pool[0]
    if len(pool) > 1:
        ranked = sorted(pool, key=lambda item: _array_richness(item[1]), reverse=True)
        if _array_richness(ranked[0][1]) > _array_richness(ranked[1][1]):
            return ranked[0]
    return None, []


def product_metadata(data, target: str) -> dict[str, str] | None:
    """Keep only public offer fields for the product identified by this page."""
    meta = data.get("meta") if isinstance(data, dict) else None
    markup = meta.get("micro_marking") if isinstance(meta, dict) else None
    item = markup.get("product") if isinstance(markup, dict) else None
    if not isinstance(item, dict):
        return None
    path = urlsplit(target).path.rstrip("/")
    slug = item.get("slug")
    if not slug or path.rsplit("/", 1)[-1] != slug or not _product_path(path):
        return None
    if canonical := meta.get("canonical"):
        if not isinstance(canonical, str):
            return None
        try:
            resolved = urljoin(target, canonical)
            if origin(target) != origin(resolved) or urlsplit(resolved).path.rstrip("/") != path:
                return None
        except ValueError:
            return None
    name, code, price = item.get("name"), item.get("code"), item.get("price")
    if not isinstance(name, str) or not name.strip() or len(name) > 500:
        return None
    if type(code) not in (int, str) or not re.fullmatch(r"[\w][\w.-]{0,99}", str(code)):
        return None
    if not re.fullmatch(r"\d{1,18}(?:\.\d{1,6})?", str(price)) or not float(price):
        return None
    return {"name": name.strip(), "sku": str(code), "price": str(price)}


_SERVER_STATUS = re.compile(r"(?:(?:http(?: error)?|error) )?5[0-9]{2}\b[ :–-]*", re.I)
_SERVER_MESSAGE = re.compile(
    r"(?:(?:oops[!…. ]+)?something went wrong[.! ]+)?"
    r"(?:(?:internal )?server error|bad gateway|service unavailable|gateway timeout|"
    r"(?:the )?server encountered an (?:internal|unexpected) error(?: [a-z ]+request)?)"
    r"[.!]?(?: (?:please )?(?:try again(?: later)?|reload the page)[.!]?)?(?: return home| go back)?"
    r"|(?:(?:упс[!…. ]+)?что-то пошло не так[.! ]+)?"
    r"(?:внутренняя ошибка сервера|сервер столкнулся с (?:неожиданной )?ошибкой(?:, [а-яё ]+запрос)?)"
    r"[.!]?(?: [а-яё, ]*перезагрузить страницу[.!]?)?(?: вернуться на сайт)?",
    re.I,
)


def _server_error_document(page) -> bool:
    """Require a 5xx marker and an entire visible message, never a substring or a blank app."""
    lines = page.sections.get("text", ())
    if not lines or page.sections.get("records") or sum(map(len, lines)) > 500:
        return False
    text = " ".join(lines)
    if status := _SERVER_STATUS.match(text):
        text = text[status.end() :]
    elif not _SERVER_STATUS.fullmatch(page.title) and not any(
        _SERVER_STATUS.fullmatch(image.get("alt", "").strip()) for image in page.sections.get("images", ())
    ):
        return False
    return bool(_SERVER_MESSAGE.fullmatch(text))


def add_product_metadata(page, matches):
    if not matches or page.sections.get("product_details"):
        return
    item = matches[0]
    if any(other != item for other in matches[1:]):
        page.warnings.append("conflicting_product_metadata")
        return
    page.sections["product_details"] = [item]
    page.sections["product_evidence"] = [
        {
            **dict.fromkeys(item, "network_metadata"),
            "basis": {"sku": "product_code", "price": "product_metadata"},
            "observations": {key: {"network_metadata": value} for key, value in item.items()},
        }
    ]
    if _server_error_document(page):
        page.sections["product_evidence"][0]["error_document"] = True


def _product_path(path: str) -> bool:
    return bool(re.search(r"/(?:product|products|item|dp|p)/[^/]+$", path.rstrip("/"), re.I))


def _secondary_products(source):
    path = urlsplit(source.get("url", "")).path.lower().split("/")
    pointer = source.get("row_path", "").lower().split("/")
    return bool(
        {"recommendations", "suggestions", "autocomplete", "related-products", "upsells"}.intersection(
            path + pointer
        )
    ) or pointer[-2:] == ["product", "categories"]


def _select_primary_network_response(responses, sections, heading: str, matches: list[int]) -> int | None:
    eligible = [
        idx
        for idx, source in enumerate(responses)
        if not source.get("secondary_products")
        and (vals := sections.get(source["section"]))
        and all(isinstance(r, dict) for r in vals)
    ]
    if not eligible:
        return None
    match_set = set(matches)
    pool = [idx for idx in eligible if idx in match_set] or eligible

    def score(idx: int):
        source = responses[idx]
        vals = sections[source["section"]]
        leaf = source.get("row_path", "").split("/")[-1].lower()
        url_segments = [seg for seg in urlsplit(source.get("url", "")).path.lower().split("/") if seg]
        is_aux = leaf in AUXILIARY_COLLECTION_KEYS or any(
            seg in AUXILIARY_COLLECTION_KEYS for seg in url_segments
        )
        has_paging = bool(source.get("has_next") or source.get("next_cursor") or source.get("total"))
        url_matches = any(relevant(seg, heading) for seg in url_segments)
        return (
            not is_aux,
            source.get("method") == "POST",
            idx in match_set,
            url_matches,
            has_paging,
            leaf in PRIMARY_COLLECTION_KEYS,
            _array_richness(vals),
            len(vals),
        )

    return max(pool, key=score)


def network_datasets(page, url, responses, rows, *, explicit=False):
    """Keep every observed set addressable. Promote a contextual match or primary SPA dataset when DOM has 0 rows."""
    page.sections.update(network=responses, network_records=rows)
    heading = page.title + " " + urlsplit(url).path
    product_page = bool(page.sections.get("product_details")) or _product_path(urlsplit(url).path)
    matches = []
    for i, source in enumerate(responses, 1):
        start = source["offset"]
        values = rows[start : start + source["rows"]]
        source["section"] = name = f"response_{i}"
        page.sections[name] = values
        if product_page and _secondary_products(source):
            source["secondary_products"] = True
            continue
        key = source["row_path"].split("/")[-1].lower()
        if relevant(key, heading) and all(isinstance(row, dict) for row in values):
            matches.append(i - 1)
    if explicit or page.method in ("table", "story_rows"):
        return
    extracted = page.sections.get("records", [])
    index = None
    if len(matches) == 1:
        index = matches[0]
    elif (
        len(responses) == 1
        and not responses[0].get("secondary_products")
        and (
            responses[0].get("method") == "POST"
            or not extracted
            or (page.method == "repeated_elements" and len(extracted) == len(rows))
        )
    ):
        index = 0
    elif not extracted and len(responses) > 1:
        index = _select_primary_network_response(responses, page.sections, heading, matches)
    if index is not None:
        if extracted:
            page.sections["dom_records"] = extracted
        chosen = responses[index]
        chosen["selected"] = True
        page.records("browser_json", page.sections[chosen["section"]])
    elif len(responses) > 1:
        page.warnings.append("multiple_network_datasets")
