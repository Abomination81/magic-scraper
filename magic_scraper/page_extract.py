"""Deterministic extraction for the single-URL MCP path. No script evaluation here."""

from __future__ import annotations

import csv
from collections import Counter
from dataclasses import dataclass, field
from io import StringIO
import json
import re
from urllib.parse import parse_qs, unquote, urlsplit

from bs4 import BeautifulSoup
from lxml import etree
from soupsieve import compile as compile_css, SelectorSyntaxError
from abom81.selectorless import mine_records

from .page_sources import dataset_sources, datatable
from .page_hydration import mine_hydration_and_apis
from .page_forms import webforms
from .page_events import event_details
from .page_products import product_details
from .page_data import envelope, quantity, specialized, reference_links
from .page_tables import html_tables, story_rows, tabular, text_of
from .recipes import find_rows, pointer, link_next, query_set
from .urls import normalize_url, safe_url, SECRET


@dataclass
class Page:
    kind: str
    title: str = ""
    sections: dict[str, list] = field(default_factory=dict)
    method: str = ""
    next_url: str = ""
    warnings: list[str] = field(default_factory=list)
    needs_browser: bool = False
    next_htmx: bool = False
    observed_url: str = ""
    fast_css: bool = False
    empty_selector_offsets: list[int] = field(default_factory=list)
    empty_app_root: str = ""

    def records(self, method, rows):
        self.method = method
        self.sections["records"] = rows


def absolute(value, base):
    try:
        if isinstance(value, str) and 0 < len(value.strip()) <= 8000:
            return normalize_url(value, base)
    except ValueError:
        pass
    return ""


def selector(value):
    if not value or len(value) > 512:
        raise ValueError("CSS selectors must contain 1 to 512 characters")
    try:
        return compile_css(value)
    except (SelectorSyntaxError, NotImplementedError, ValueError) as exc:
        raise ValueError("Invalid CSS selector") from exc


def selectors(row, fields, next_selector):
    if len(fields) > 40 or any(not k or len(k) > 100 for k in fields):
        raise ValueError("Use at most 40 named fields with names up to 100 characters")
    compiled = {}
    for name, expression in fields.items():
        match = re.fullmatch(r"(.*?)::attr\(([\w:-]+)\)", expression)
        css, attr = match.groups() if match else (expression.removesuffix("::text"), "")
        if attr and (SECRET.search(attr) or attr.lower() in {"value", "nonce", "srcdoc"}):
            raise ValueError("Private form and credential attributes cannot be selected")
        compiled[name] = (selector(css) if css else None, attr)
    return (selector(row) if row else None, compiled, selector(next_selector) if next_selector else None)


def select_rows(soup, base, row, fields):
    items = row.select(soup, limit=10001) if row else [soup]
    for item in items:
        if not fields:
            yield {"text": text_of(item)}
            continue
        values = {}
        for name, (css, attr) in fields.items():
            node = css.select_one(item) if css else item
            value = (node.get(attr) if attr else text_of(node)) if node else None
            if isinstance(value, list):
                value = " ".join(value)
            if value and attr.lower() in ("href", "src", "data-src", "action"):
                value = safe_url(absolute(value, base)) or None
            values[name] = value
        yield values if any(v is not None and v != "" for v in values.values()) else None


def load_json(text):
    def invalid(_):
        raise ValueError("Non-finite JSON number")

    value = json.loads(text, parse_constant=invalid)
    json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf8")
    return value


def json_rows(data, path=None):
    if path is not None:
        if path and not path.startswith("/"):
            raise ValueError("row_path must be a JSON Pointer")
        rows = pointer(data, path, None)
        if not isinstance(rows, list):
            raise ValueError("row_path must point to an array")
        return path, rows
    try:
        path = find_rows(data)
        return path, pointer(data, path)
    except ValueError:
        return None, []


_BARE_GTIN = re.compile(r'"gtin(8|12|13|14)"\s*:\s*(0[0-9]{7,13})(?=\s*[,}])')


def _linked_data(text):
    try:
        return load_json(text), False
    except json.JSONDecodeError as exc:
        # Some product feeds emit an unquoted GTIN with a leading zero. Repair
        # only the offending numeric token and require valid JSON afterwards.
        match = _BARE_GTIN.search(text, max(0, exc.pos - 64), exc.pos + 64)
        if not match or match.start(2) + 1 != exc.pos or len(match[2]) != int(match[1]):
            raise
        fixed = text[: match.start(2)] + '"' + match[2] + '"' + text[match.end(2) :]
        return load_json(fixed), True


def embedded(soup, page):
    best = []
    recovered = []
    for script in soup.find_all("script", limit=300):
        if (script.get("id") or "").strip() == "__NUXT_DATA__":
            continue
        mime = script.get("type", "").lower().split(";")[0].strip()
        if mime not in ("application/json", "application/ld+json") and script.get("id") != "__NEXT_DATA__":
            continue
        text = script.string or ""
        if mime == "application/ld+json":
            # Some templates append a JS terminator to the JSON-LD value.
            text = text.rstrip().removesuffix(";")
        try:
            if mime == "application/ld+json":
                data, repaired = _linked_data(text)
                if repaired:
                    recovered.append(data)
                    continue
            else:
                data = load_json(text)
        except (ValueError, RecursionError):
            if "invalid_embedded_json" not in page.warnings:
                page.warnings.append("invalid_embedded_json")
            continue
        if mime == "application/ld+json":
            graph = data.get("@graph", data) if isinstance(data, dict) else data
            page.sections.setdefault("json_ld", []).extend(graph if isinstance(graph, list) else [graph])
        else:
            path, rows = json_rows(data)
            if rows:
                page.sections.setdefault("embedded", []).append(
                    {"source": script.get("id") or mime, "row_path": path, "count": len(rows)}
                )
                if len(rows) > len(best):
                    best = rows
    # Never let repaired markup displace an existing valid offer.
    if recovered:
        page.warnings.append("repaired_json_ld_gtin")
        if not page.sections.get("json_ld"):
            for data in recovered:
                graph = data.get("@graph", data) if isinstance(data, dict) else data
                page.sections.setdefault("json_ld", []).extend(graph if isinstance(graph, list) else [graph])
    if best:
        page.sections["embedded_records"] = best
    return best


_NEXT_REL = compile_css('a[rel~="next" i][href],link[rel~="next" i][href]')
_NEXT_LINK = compile_css('li.next a[href], a.next[href], a[aria-label="next page" i][href]')
_NEXT_BUTTON = compile_css("button[hx-get], a[hx-get], [data-hx-get], nav a[href], .pagination a[href]")
_NEXT_LABEL = re.compile(
    r"(?:load|show|view) more(?: results| items| posts)?|next(?: page)?(?:\s*:?\s*\d+(?: of [\d,]+)?)?[ ›»→]*",
    re.I,
)
_PENDING = compile_css('#search-results:empty, [role="feed"]:empty, [aria-busy="true"][role="list"]')
_MOUNT = compile_css("#root:empty, #app:empty, #__next:empty, #__nuxt:empty, [data-v-app]:empty")


def _document_signals(soup, next_link):
    """Check navigation and empty containers in document order before removing hidden nodes."""
    primary = secondary = fallback = pending = mount = None
    seen_next_list_item = False
    for tag in soup.find_all(True):
        attrs = tag.attrs
        if (
            pending is None
            and (attrs.get("id") == "search-results" or "role" in attrs)
            and _PENDING.match(tag)
        ):
            pending = tag
        if (
            mount is None
            and (attrs.get("id") in ("root", "app", "__next", "__nuxt") or "data-v-app" in attrs)
            and _MOUNT.match(tag)
        ):
            mount = tag
        if next_link or primary is not None:
            continue
        if "rel" in attrs and _NEXT_REL.match(tag):
            primary = tag
            continue
        if secondary is not None:
            continue
        if tag.name == "li" and "next" in attrs.get("class", ()):
            seen_next_list_item = True
        link = tag.name == "a" and "href" in attrs
        if (
            link
            and (seen_next_list_item or "next" in attrs.get("class", ()) or "aria-label" in attrs)
            and _NEXT_LINK.match(tag)
        ):
            secondary = tag
            continue
        if fallback is None and (link or "hx-get" in attrs or "data-hx-get" in attrs):
            label = tag.get("aria-label") or text_of(tag)
            if _NEXT_LABEL.fullmatch(label) and _NEXT_BUTTON.match(tag):
                fallback = tag
    next_tag = next_link.select_one(soup) if next_link else primary or secondary or fallback
    return next_tag, pending, mount


def extract_html(body: str, url: str, selection: tuple, *, render_probe: bool = False) -> Page:
    row, fields, next_link = selection
    soup = BeautifulSoup(body, "lxml")
    # Forced rendering only needs empty_app_root. A possible mount still needs
    # full extraction on this tree to rule out visible content and static offers.
    if render_probe and _MOUNT.select_one(soup) is None:
        return Page("html")
    page = Page("html", text_of(soup.title)[:500])
    base_tag = soup.find("base", href=True)
    base = (absolute(base_tag["href"], url) if base_tag else "") or url
    next_tag, pending, spa_mount = _document_signals(soup, next_link)
    mount_id = spa_mount.get("id") if spa_mount is not None else None
    if next_tag:
        fragment_url = next_tag.get("hx-get") or next_tag.get("data-hx-get")
        href = fragment_url or next_tag.get("href", "")
        if (
            href
            and not href.startswith("#")
            and not next_tag.has_attr("disabled")
            and next_tag.get("aria-disabled") != "true"
        ):
            page.next_url = absolute(href, base)
            page.next_htmx = bool(fragment_url and page.next_url)
        if not page.next_url and (next_link or not next_tag.find_parent(class_="dataTables_paginate")):
            page.warnings.append("next_link_has_no_http_url")
    has_scripts = bool(soup.script)
    if (
        "punish-component" in body
        and soup.body
        and soup.body.find("punish-component", recursive=False)
        and soup.find("script", src=re.compile(r"/captcha/", re.I))
        and not soup.body.get_text(strip=True)
    ):
        page.warnings.append("empty_verification_widget")
    state_rows = embedded(soup, page)
    hydration_rows = mine_hydration_and_apis(soup, url, page)
    if hydration_rows and len(hydration_rows) > len(state_rows):
        state_rows = hydration_rows
        page.sections["embedded_records"] = hydration_rows
    dataset_sources(soup, url, page)
    if grid := datatable(soup):
        export = absolute(grid.pop("export", ""), base)
        if export:
            page.sections.setdefault("downloads", []).append(dict(url=safe_url(export), source="datatables"))
        page.sections["pagination"] = [grid]
    if pending is not None:
        page.warnings.append("unpopulated_results_container")
    if not (row or fields) and (
        "data-sku" in body
        or "ProductGroup" in body
        or "product__sku" in body
        or ("product_main" in body and "price_color" in body)
        or "/offer-listing/" in body
        or "AggregateOffer" in body
        or "price-list" in body
        or ("dataLayer" in body and '"ecommerce"' in body)
        or "-pricenew" in body
        or re.search(
            r"detail-adno|product-reference|bestellnummer|artikelnummer|商品編號|特價|最低價|售價", body, re.I
        )
        or re.search(
            r"""schema\.org/(?:Product|Offer)|itemprop\s*=\s*['"]?(?:price|sku|availability)|product:(?:price|sku|availability)|og:price|priceblock_|product-code|/dp/[A-Z0-9]{10}|product-price|product-sku|add-to-cart|["']Product["']""",
            body,
            re.I,
        )
    ):
        product_details(soup, url, page)
    if not (row or fields) and soup.address and soup.h1 and (event := event_details(soup, url)):
        page.sections["event_details"] = [event]
    for tag in soup.select('script, style, noscript, template, [hidden], [aria-hidden="true" i], svg'):
        if tag.parent:
            tag.decompose()
    for tag in soup.select("[style]"):
        # DataTables collapses entire data columns to fit the viewport. Keep their logical positions.
        if tag.name in ("td", "th") and tag.find_parent("table", class_="dataTable"):
            continue
        if tag.parent and re.search(
            r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", tag.get("style", ""), re.I
        ):
            tag.decompose()
    articles = soup.find_all("article", limit=2)
    main = (
        soup.select_one('main, [role="main"]')
        or (articles[0] if len(articles) == 1 else None)
        or soup.body
        or soup
    )
    metadata = []
    for tag in soup.find_all("meta", limit=100):
        name = tag.get("name") or tag.get("property", "")
        if name.lower() in {
            "description",
            "author",
            "keywords",
            "article:published_time",
            "og:title",
            "og:description",
            "og:image",
            "og:type",
            "og:url",
        }:
            value = tag.get("content", "")
            if name.lower() in {"og:image", "og:url"}:
                value = safe_url(absolute(value, base))
            if value:
                metadata.append({"name": name, "content": value})
    page.sections["metadata"] = metadata
    links, images, known = [], [], set()
    for tag in soup.find_all(["a", "img", "iframe", "link"]):
        if tag.name == "link" and not set(tag.get("rel", [])) & {"alternate", "canonical", "next", "prev"}:
            continue
        target = absolute(tag.get("href") or tag.get("data-src") or tag.get("src"), base)
        if not target or (tag.name, target) in known:
            continue
        known.add((tag.name, target))
        if tag.name == "img":
            images.append({"url": safe_url(target), "alt": tag.get("alt", "")})
        else:
            links.append(
                {
                    "url": safe_url(target),
                    "text": (text_of(tag) or tag.get("title", ""))[:500],
                    "kind": tag.name,
                    "rel": tag.get("rel", []),
                }
            )
        if len(known) >= 5000:
            page.warnings.append("link_limit")
            break
    page.sections.update(links=links, images=images)
    known_downloads = {d["url"] for d in page.sections.get("downloads", [])}
    for link in links:
        if link["kind"] != "a" or link["url"] in known_downloads:
            continue
        suffix = urlsplit(link["url"]).path.rsplit(".", 1)[-1].lower()
        if suffix in ("csv", "tsv", "xlsx", "xls", "parquet", "zip", "geojson", "jsonl", "pdf"):
            page.sections.setdefault("downloads", []).append(
                dict(url=link["url"], format=suffix, text=link["text"], source="anchor")
            )
            known_downloads.add(link["url"])
    explicit = row or fields
    is_form = not explicit and webforms(soup, base, page)
    table = [] if is_form else html_tables(soup, page, base)
    if explicit:
        rows, chars = [], 0
        for offset, record in enumerate(select_rows(soup, base, row, fields)):
            if offset >= 10000:
                page.warnings.append("selector_row_limit")
                break
            if record is None:
                page.empty_selector_offsets.append(offset)
                continue
            chars += len(json.dumps(record, ensure_ascii=False))
            if chars > 4_000_000:
                page.warnings.append("selector_row_limit")
                break
            rows.append(record)
        if page.empty_selector_offsets:
            page.warnings.append("empty_selector_rows")
        page.records("css", rows)
    elif is_form or pending is not None:
        pass
    elif (
        "csv" in page.title.lower()
        and len([d for d in page.sections.get("downloads", []) if d.get("format") == "csv"]) >= 3
    ):
        page.records("csv_catalog", [d for d in page.sections["downloads"] if d.get("format") == "csv"])
    elif stories := story_rows(soup, base):
        page.records("story_rows", stories)
    elif table:
        page.records("table", table)
        for info in page.sections["tables"]:
            info["selected"] = (
                page.sections[info["section"]] is table or page.sections.get("combined_tables") is table
            )
    elif state_rows:
        page.records("embedded_json", state_rows)
    else:
        # Some publishers wrap both filters and the results in a single search form.
        results = (
            main.select_one(
                '#search-results, #js-results, [role="feed"], .search-results-list, .finder-results'
            )
            or main
        )
        for tag in results.select(
            'nav, footer, [role="navigation"], [role="menu"], [role="search"], form, select, .pagination'
        ):
            if tag.parent:
                tag.extract()
        mined = mine_records(str(results))
        if mined["records"]:
            href_fields = {
                label for path, label in mined["rule"].get("labels", {}).items() if path.endswith("@href")
            }
            for record in mined["records"]:
                for key, value in record.items():
                    if key in href_fields:
                        record[key] = safe_url(absolute(value, base))
            page.records("repeated_elements", mined["records"])
        elif page.sections.get("json_ld"):
            useful = [
                item
                for item in page.sections["json_ld"]
                if isinstance(item, dict)
                and item.get("@type")
                not in (
                    "Organization",
                    "WebSite",
                    "BreadcrumbList",
                    "WebPage",
                    "SearchResultsPage",
                    "CollectionPage",
                    "Dataset",
                )
            ]
            if useful:
                page.records("json_ld", useful)
    if (
        not explicit
        and not is_form
        and pending is None
        and not page.method
        and page.sections.get("product_details")
    ):
        page.records("product_details", page.sections["product_details"])
        if page.sections["product_evidence"][0].get("conflicts"):
            page.warnings.append("conflicting_fields")
    for tag in main.select("nav, footer, aside"):
        if tag.parent:
            tag.decompose()
    lines = [re.sub(r"\s+", " ", s).strip() for s in main.stripped_strings]
    page.sections["text"] = [s for s in lines if s]
    length = sum(map(len, lines))
    if (
        not explicit
        and page.method in ("", "repeated_elements", "json_ld")
        and any(
            re.fullmatch(
                r"(?:search(?: service)? (?:temporarily |is currently )?unavailable|"
                r"(?:couldn['’]t|failed to|unable to) load (?:results|companies|listings|jobs|products|items|data))"
                r"(?:[.!](?: (?:check your connection|please try again|try again).*)?)?",
                line,
                re.I,
            )
            for line in lines
        )
    ):
        page.sections.pop("records", None)
        page.method = ""
        page.warnings.append("search_service_unavailable")
    page.needs_browser = (
        not is_form
        and has_scripts
        and (
            pending is not None
            or (
                spa_mount is not None
                and not page.sections.get("records")
                and not page.sections.get("datasets")
            )
            or (bool(explicit) and not page.sections["records"])
            or (not page.sections.get("records") and length < 100 and not page.sections.get("datasets"))
            or (length < 100 and page.method == "json_ld")
        )
    )
    if (
        page.needs_browser
        and not length
        and mount_id in ("root", "app", "__next", "__nuxt")
        and not any(page.sections.get(key) for key in ("records", "datasets", "product_details"))
    ):
        page.empty_app_root = mount_id
    return page


def extract_xml(body, url):
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    root = etree.fromstring(re.sub(r"^\s*<\?xml[^>]*\?>", "", body).encode(), parser=parser)
    kind = etree.QName(root).localname
    page = Page(kind)
    pagelinks = root.xpath("./*[local-name()='link' and @rel='next']/@href")
    if pagelinks:
        page.next_url = absolute(pagelinks[0], url)
    rows = []
    if kind == "registry":
        for item in root.xpath("//*[local-name()='record']"):
            row = {"registry": item.getparent().get("id", "")}
            for child in item:
                if not isinstance(child.tag, str):
                    continue
                key = etree.QName(child).localname
                if key in ("name", "file", "value", "description", "status"):
                    row[key] = "".join(child.itertext()).strip()
                elif key == "xref" and child.get("data"):
                    row.setdefault("references", []).append(child.get("data"))
            if row.get("name") or row.get("value"):
                rows.append(row)
        if rows:
            page.records("registry_xml", rows)
            return page
    for item in root.xpath(
        "//*[local-name()='item' or local-name()='entry' or local-name()='url' or local-name()='sitemap']"
    ):
        row = {}
        for child in item:
            if not isinstance(child.tag, str):
                continue
            key = etree.QName(child).localname
            value = child.get("href") or "".join(child.itertext()).strip()
            if not value and len(child.attrib) == 1:
                attr, raw = next(iter(child.attrib.items()))
                if etree.QName(attr).localname.lower() in ("value", "date", "term", "url", "code"):
                    value = raw
            if key in ("link", "loc") and value:
                value = safe_url(absolute(value, url)) or value
            if key in row:
                if not isinstance(row[key], list):
                    row[key] = [row[key]]
                row[key].append(value)
            else:
                row[key] = value
        if row:
            rows.append(row)
    if rows:
        page.records("xml_entries", rows)
    else:
        # XML statistics often encode a series as repeated empty elements with values in attributes.
        # Use the full path, since a grouping element may have the same name as a data element.
        def path_for(node):
            return tuple(reversed([node.tag, *[x.tag for x in node.iterancestors()]]))

        def leaves():
            return (
                node for node in root.iter() if isinstance(node.tag, str) and node.attrib and not len(node)
            )

        counts = Counter(path_for(node) for node in leaves())
        if counts and counts.most_common(1)[0][1] >= 2:
            tag_path = counts.most_common(1)[0][0]
            remaining = 32_000_000
            for node in leaves():
                if path_for(node) != tag_path:
                    continue
                row = {}
                for level, part in enumerate([node, *node.iterancestors()]):
                    for attr, value in part.attrib.items():
                        name = etree.QName(attr).localname
                        if name in row:
                            name = f"ancestor_{level}.{name}" if level else attr
                        row[name] = value
                if node.text and node.text.strip():
                    row["#text"] = node.text.strip()
                remaining -= sum(len(k) + len(v) + 6 for k, v in row.items())
                if remaining < 0 or len(rows) >= 100_000:
                    page.warnings.append("xml_expansion_limit")
                    break
                rows.append(row)
            page.records("xml_attributes", rows)
            return page
        page.sections["text"] = [s.strip() for s in root.itertext() if s.strip()]
    return page


def numbered_page(data, path, rows, page, url):
    """Follow an advertised page count only when it agrees with the requested position."""
    if not rows or path is None:
        return
    if isinstance(data, list):
        sources = [data[0]] if path == "/1" and len(data) == 2 else []
    elif isinstance(data, dict):
        sources = [data, data.get("pagination"), data.get("meta")]
    else:
        return
    params = parse_qs(urlsplit(url).query, keep_blank_values=True)
    for meta in sources:
        if not isinstance(meta, dict):
            continue
        number = meta.get("page")
        pages = meta.get("pages", meta.get("total_pages"))
        if type(number) is not int or type(pages) is not int or not 1 <= number <= pages:
            continue
        page.sections["pagination"] = [
            {"page": number, "pages": pages, "rows": len(rows), "total": quantity(meta.get("total"))}
        ]
        requested = params.get("page", ["1"])
        if requested != [str(number)]:
            page.warnings.append("page_number_mismatch")
        elif number < pages and not page.next_url:
            page.next_url = query_set(url, "page", number + 1)
        return


def fixed_width(lines):
    """Require a header ruler and clean boundaries in every row before interpreting text."""
    if (
        not 4 <= len(lines) <= 100_002
        or len(lines[1]) > 8192
        or not re.fullmatch(r" *-{2,}(?: +-+){2,} *", lines[1])
    ):
        return
    spans = [m.span() for m in re.finditer(r"-+", lines[1])]
    if len(spans) > 128:
        return
    breaks = [(0, spans[0][0]), *[(a[1], b[0]) for a, b in zip(spans, spans[1:])]]
    if any(
        "\t" in line or line[spans[-1][1] :].strip() or any(line[i:j].strip() for i, j in breaks)
        for i, line in enumerate(lines)
        if i != 1
    ):
        return
    headers = [lines[0][i:j].strip() for i, j in spans]
    if not all(headers) or len(set(headers)) != len(headers):
        return
    for line in lines[2:]:
        if line.strip():
            yield {key: line[i:j].strip() for key, (i, j) in zip(headers, spans)}


def disposition_name(headers) -> str:
    raw = ""
    for key, val in (headers or {}).items():
        if key.lower() == "content-disposition":
            raw = val
            break
    if not raw:
        return ""
    star = re.search(r"filename\*\s*=\s*(?:UTF-8|utf-8)''([^;\s]+)", raw)
    if star:
        return _basename(unquote(star.group(1)))
    plain = re.search(r'filename\s*=\s*(?:"([^"]+)"|([^;\s]+))', raw, re.I)
    if plain:
        return _basename(plain.group(1) or plain.group(2) or "")
    return ""


def _basename(name: str) -> str:
    return name.strip().replace("\\", "/").rsplit("/", 1)[-1][:255]


def _looks_like_jsonl(body: str) -> bool:
    sample = [line.strip() for line in body.splitlines()[:10] if line.strip()]
    return len(sample) >= 2 and all(line.startswith("{") and line.endswith("}") for line in sample)


def extract_page(body, url, headers, selection, row_path=None, *, fast_css=False):
    mime = headers.get("content-type", "").split(";")[0].lower().strip()
    url_suffix = unquote(urlsplit(url).path).lower()
    disp_suffix = disposition_name(headers).lower()
    suffixes = (disp_suffix, url_suffix)
    body = body.lstrip("\ufeff")
    if (
        "ndjson" in mime
        or mime in {"application/jsonl", "application/jsonlines"}
        or (any(s.endswith((".jsonl", ".ndjson")) for s in suffixes) and "html" not in mime)
        or (
            mime in ("", "text/plain", "application/octet-stream")
            and "\x00" not in body
            and _looks_like_jsonl(body)
        )
    ):
        page = Page("jsonl")
        page.records("json_lines", [load_json(line) for line in body.splitlines() if line.strip()])
    elif "json" in mime or (
        (
            not mime
            or mime == "text/plain"
            or (
                mime == "application/octet-stream"
                and any(s.endswith((".json", ".geojson")) for s in suffixes)
            )
        )
        and body.lstrip().startswith(("{", "["))
    ):
        data = load_json(body)
        shaped = Page("json")
        if row_path is None and specialized(data, shaped):
            return shaped
        if (
            row_path is None
            and isinstance(data, dict)
            and data.get("type") == "Feature"
            and isinstance(data.get("properties"), dict)
            and "geometry" in data
        ):
            page = Page("json")
            page.records("geojson_feature", [data])
            return page
        if (
            isinstance(data, dict)
            and isinstance(data.get("filings"), dict)
            and row_path in (None, "/filings/recent")
        ):
            columns = data["filings"].get("recent")
            if (
                isinstance(columns, dict)
                and {"accessionNumber", "filingDate", "primaryDocument", "form"} <= columns.keys()
            ):
                if (
                    not all(isinstance(v, list) for v in columns.values())
                    or len({len(v) for v in columns.values()}) != 1
                ):
                    raise ValueError("filing_columns_misaligned")
                page = Page("json")
                page.records(
                    "filing_columns", [dict(zip(columns, values)) for values in zip(*columns.values())]
                )
                if isinstance(data["filings"].get("files"), list):
                    page.sections["filing_history"] = data["filings"]["files"]
                return page
        if (
            row_path is None
            and isinstance(data, dict)
            and isinstance(data.get("results"), list)
            and isinstance(data.get("pagination"), dict)
            and data["results"]
        ):
            row_path = "/results"
        path, rows = json_rows(data, row_path)
        page = Page("json")
        if path is None:
            page.sections["document"] = [data]
            if (
                isinstance(data, dict)
                and data
                and all(not isinstance(v, (list, dict)) for v in data.values())
            ):
                page.records("json_object", [data])
            elif isinstance(data, dict) and data:
                page.warnings.append("no_unique_array_use_row_path")
        else:
            page.records(f"json_pointer:{path}", rows)
        if isinstance(data, dict):
            links = data.get("links")
            value = data.get("next") or (links.get("next") if isinstance(links, dict) else None)
            if isinstance(value, dict):
                value = value.get("href")
            if isinstance(value, str) and value.startswith(("http://", "https://", "/", "?", "./", "../")):
                page.next_url = absolute(value, url)
        if not page.next_url:
            page.next_url = absolute(link_next(headers), url)
        numbered_page(data, path, rows, page, url)
        envelope(data, path, rows, page, url)
        reference_links(page, url)
    elif (
        (
            mime in ("", "text/plain", "application/octet-stream")
            and parse_qs(urlsplit(url).query).get("format") == ["csv"]
            and "," in body.split("\n", 1)[0]
            and "\x00" not in body
        )
        or mime in ("text/csv", "text/tab-separated-values", "application/csv")
        or (any(s.endswith((".csv", ".tsv")) for s in suffixes) and "html" not in mime and "\x00" not in body)
    ):
        delimiter = "\t" if any(s.endswith(".tsv") for s in suffixes) or "tab-separated" in mime else ","
        reader = csv.reader(StringIO(body, newline=""), delimiter=delimiter, strict=True)
        page = Page("tsv" if delimiter == "\t" else "csv")
        page.records("first_row_headers", list(tabular(next(reader, []), reader)))
    elif "html" in mime or body.lstrip().lower().startswith(("<!doctype html", "<html")):
        page = None
        if fast_css:
            from .static_projection import try_projection

            page = try_projection(body, url, selection)
            if page is not None:
                page.fast_css = True
        if page is None:
            page = extract_html(body, url, selection)
    elif "xml" in mime or body.lstrip().startswith("<?xml"):
        page = extract_xml(body, url)
    elif (not mime or mime.startswith("text/")) and "\x00" not in body:
        page = Page("text", sections={"text": body.splitlines()})
        aligned = list(fixed_width(page.sections["text"]))
        if aligned:
            page.records("fixed_width", aligned)
    else:
        page = Page("file", warnings=["use_download_resource_or_collect_site"])
    if not page.next_url and not selection[2]:
        page.next_url = absolute(link_next(headers), url)
    return page
