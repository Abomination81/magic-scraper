"""Opt-in record projection for explicit, static HTML selections."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

from bs4.builder import HTMLTreeBuilder
from selectolax.lexbor import LexborHTMLParser, SelectolaxError

from .urls import safe_url

if TYPE_CHECKING:
    from .page_extract import Page


_NAME = r"[a-zA-Z_][a-zA-Z_0-9-]*"
_ATTRIBUTE = rf"""\[({_NAME})(?:(~?=)("{_NAME}"|'{_NAME}'|{_NAME})(?: ([is]))?)?\]"""
_SUFFIX = rf"(?:[.#]{_NAME}|{_ATTRIBUTE})"
_COMPOUND = rf"(?:{_NAME}{_SUFFIX}*|{_SUFFIX}+)"
_SIMPLE = re.compile(rf"{_COMPOUND}(?:(?:\s*>\s*|\s+){_COMPOUND})*")
_LISTS = HTMLTreeBuilder.DEFAULT_CDATA_LIST_ATTRIBUTES
_LIST_NAMES = set().union(*_LISTS.values())
_PLAIN_PATH = re.compile(r"[A-Za-z0-9/_~-]+")
_HIDDEN = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", re.I)
_REMOVE = 'script, style, noscript, template, [hidden], [aria-hidden="true" i], svg, [style]'
_ANCHOR = re.compile(r"<(/?)a(?=[\s/>])", re.I)
_TAG_END = re.compile(r"""(?:[^<>"']++|"[^"]*+"|'[^']*+')*+>""")
_ANCHOR_END = re.compile(r"\s*>")
_CONTAINERS = (HTMLTreeBuilder.DEFAULT_BLOCK_ELEMENTS - {"hr"}) | {
    "span",
    "button",
    "script",
    "style",
    "template",
    "iframe",
    "b",
    "i",
    "strong",
    "em",
}
_SELF_CLOSING = re.compile(r"<([a-z][\w:-]*)(?=[\s/])[^<>]*/\s*>", re.I)
_TEMPLATE_SIGNAL = re.compile(
    r"<(?:script|title|base|nav)(?=[\s/>])|\b(?:hx-get|aria-label)="
    r'|\b(?:rel|class)="[^"]*\b(?:next|pagination)\b|role="(?:feed|list)"|id="search-results"',
    re.I,
)


def _pattern(selector):
    pattern = selector.pattern.strip()
    if not _SIMPLE.fullmatch(pattern):
        return None
    # HTML5 can insert these containers even when the input omits them.
    if re.search(r"(?:^|[\s>])(html|head|body|tbody|colgroup)\b", pattern, re.I):
        return None
    for attr, op, *_ in re.findall(_ATTRIBUTE, pattern):
        if op and (attr.lower() == "type" or (op == "=" and attr.lower() in _LIST_NAMES - {"rel"})):
            return None
    # Lexbor defaults to case-insensitive comparison for some HTML attributes.
    return re.sub(_ATTRIBUTE, lambda m: m[0][:-1] + " s]" if m[2] and not m[4] else m[0], pattern)


def _text(node):
    # Keep whitespace within each string but omit whitespace-only strings, like stripped_strings.
    value = node.text(separator="\0", strip=True)
    return " ".join(filter(None, value.split("\0"))) if "\0" in value else value


def _remove_hidden(tree):
    # A selector list can return one node more than once. Remove descendants before their parents.
    nodes = {node.mem_id: node for node in tree.css(_REMOVE)}
    for node in reversed(nodes.values()):
        attrs = node.attrs
        if (
            node.tag not in {"script", "style", "noscript", "template", "svg"}
            and "hidden" not in attrs
            and (attrs.get("aria-hidden") or "").lower() != "true"
        ):
            if not _HIDDEN.search(attrs.get("style") or ""):
                continue
            if node.tag in ("td", "th") and tree.css_first("table.dataTable"):
                return False
        if node.tag in ("html", "body", "head"):
            return False
        node.decompose()
    return True


def _pagination(tree, page, base, pattern):
    from .page_extract import _NEXT_BUTTON, _NEXT_LABEL, _NEXT_LINK, _NEXT_REL, absolute

    if pattern:
        node = tree.css_first(pattern)
    else:
        node = tree.css_first(_NEXT_REL.pattern) or tree.css_first(_NEXT_LINK.pattern)
        if not node:
            # Full extraction reads labels before visibility filtering. An explicit
            # accessible name takes precedence even if the element contains scripts.
            for candidate in tree.css(_NEXT_BUTTON.pattern):
                label = candidate.attrs.get("aria-label")
                if not label:
                    if candidate.css_first("script, style, template, noscript"):
                        return False
                    label = _text(candidate)
                if _NEXT_LABEL.fullmatch(label):
                    return False
    if node:
        attrs = node.attrs
        fragment = attrs.get("hx-get") or attrs.get("data-hx-get")
        href = fragment or attrs.get("href")
        if (
            href
            and not href.startswith("#")
            and "disabled" not in attrs
            and attrs.get("aria-disabled") != "true"
        ):
            page.next_url = absolute(href, base)
            page.next_htmx = bool(fragment and page.next_url)
        if not page.next_url:
            if not pattern and tree.css_first(".dataTables_paginate"):
                return False
            page.warnings.append("next_link_has_no_http_url")
    return True


def _attribute(node, attr, base, root):
    attrs = node.attrs
    value = attrs.get(attr)
    if value is None:
        return "" if attr in attrs else None
    if attr in _LIST_NAMES and (attr in _LISTS["*"] or attr in _LISTS.get(node.tag, ())):
        return " ".join(value.split())
    if value and attr in ("href", "src", "data-src", "action"):
        # A normalized origin plus a plain path has no query or fragment to redact.
        if root and len(value) <= 8000 and value.startswith(root) and _PLAIN_PATH.fullmatch(value, len(root)):
            return value
        from .page_extract import absolute

        return safe_url(absolute(value, base)) or None
    return value


def _records(tree, row, fields, page, base):
    from .page_extract import absolute

    root = absolute("/", base)
    rows, chars = [], 0
    for offset, item in enumerate(tree.css(row)):
        if offset >= 10_000:
            page.warnings.append("selector_row_limit")
            break
        values = {}
        matches = {None: item}
        populated = False
        for name, pattern, attr in fields:
            if pattern not in matches:
                node = item.css_first(pattern)
                if node == item:
                    # SoupSieve field queries search descendants only.
                    descendants = item.css(pattern)
                    node = descendants[1] if len(descendants) > 1 else None
                matches[pattern] = node
            node = matches[pattern]
            value = None
            if node is not None:
                value = _attribute(node, attr, base, root) if attr else _text(node)
            values[name] = value
            populated = populated or bool(value)
        if not populated:
            page.empty_selector_offsets.append(offset)
            continue
        chars += len(json.dumps(values, ensure_ascii=False))
        if chars > 4_000_000:
            page.warnings.append("selector_row_limit")
            break
        rows.append(values)
    if page.empty_selector_offsets:
        page.warnings.append("empty_selector_rows")
    page.records("css", rows)


def _unsafe_markup(body: str, tree: LexborHTMLParser) -> bool:
    # Equal counts alone miss nested links and HTML5 reopening an anchor
    # across a block boundary. Treat ambiguous source tokens conservatively.
    opened = False
    count = 0
    for match in _ANCHOR.finditer(body):
        if bool(match[1]) != opened:
            return True
        if opened:
            if not _ANCHOR_END.match(body, match.end()):
                return True
        else:
            end = _TAG_END.match(body, match.end())
            if not end or end[0][:-1].rstrip().endswith("/"):
                return True
            count += 1
        opened = not opened
    if opened or len(tree.css("a")) > count:
        return True

    # HTML5 ignores the slash on non-void elements, which can cause a
    # hidden container to swallow subsequent visible records.
    if any(match[1].lower() in _CONTAINERS for match in _SELF_CLOSING.finditer(body)):
        return True
    # Head noscript content can escape into body. Ruby annotations are
    # excluded from BeautifulSoup stripped_strings, unlike Lexbor text.
    if tree.css_first("head noscript:empty:last-child, rt, rp"):
        return True
    # Template contents are outside Lexbor's selector tree. Full extraction
    # still sees document signals there before discarding hidden nodes.
    return any(_TEMPLATE_SIGNAL.search(node.html) for node in tree.css("template"))


def _embedded_may_warn(scripts) -> bool:
    from .page_extract import load_json

    # Match embedded()'s scan budget. Invalid data and repairable JSON-LD
    # both need the full parser to emit the appropriate diagnostic.
    for script in scripts[:300]:
        attrs = script.attrs
        if (attrs.get("id") or "").strip() == "__NUXT_DATA__":
            continue
        mime = (attrs.get("type") or "").lower().split(";")[0].strip()
        if mime not in ("application/json", "application/ld+json") and attrs.get("id") != "__NEXT_DATA__":
            continue
        text = script.text()
        if mime == "application/ld+json":
            text = text.rstrip().removesuffix(";")
        try:
            load_json(text)
        except (ValueError, RecursionError):
            return True
    return False


def _visible_content_may_warn(tree: LexborHTMLParser) -> bool:
    # Upper bounds before URL deduplication and logical table expansion.
    if len(tree.css("a, img, iframe, link")) >= 5000:
        return True
    tables = tree.css("table")
    if not tables:
        return False
    if len(tables) > 50 or tree.css_first("[rowspan], [colspan]"):
        return True
    if len(tree.css("td, th")) <= 1024:
        return False
    return any(len(table.css("td, th")) > 1024 for table in tables)


def try_projection(body: str, url: str, selection) -> Page | None:
    from .page_extract import Page, absolute

    row, fields, next_selector = selection
    if not row or not fields or "\0" in body:
        return None
    pattern = _pattern(row)
    next_pattern = _pattern(next_selector) if next_selector else None
    if not pattern or (next_selector and not next_pattern):
        return None
    columns = []
    patterns = {pattern, next_pattern or ""}
    for name, (css, attr) in fields.items():
        query = _pattern(css) if css else None
        if (css and not query) or not attr.isascii() or attr != attr.lower() or ":" in attr:
            return None
        columns.append((name, query, attr))
        if query:
            patterns.add(query)
    try:
        # Avoid quirks-mode case folding on fragments.
        source = body if body[:15].lower() == "<!doctype html>" else "<!doctype html>" + body
        tree = LexborHTMLParser(source)
        if tree.css_first('#search-results, [role="feed"], [aria-busy="true"][role="list"]'):
            return None
        if any(">" in p for p in patterns) and tree.css_first("table"):
            # Implicit tbody can change direct-child matches.
            return None
        if any("[rel=" in p.lower() for p in patterns):
            if any((n.attrs.get("rel") or "").strip() != n.attrs.get("rel") for n in tree.css("[rel]")):
                return None
        title = tree.css_first("title")
        page = Page("html", _text(title)[:500] if title else "")
        tag = tree.css_first("base[href]")
        base = (absolute(tag.attrs.get("href"), url) if tag else "") or url
        if not _pagination(tree, page, base, next_pattern):
            return None
        if _unsafe_markup(body, tree):
            return None
        scripts = tree.css("script")
        if _embedded_may_warn(scripts):
            return None
        if not _remove_hidden(tree) or _visible_content_may_warn(tree):
            return None
        _records(tree, pattern, columns, page, base)
        if scripts and not page.sections["records"]:
            return None
        return page
    except (SelectolaxError, UnicodeError):
        return None
