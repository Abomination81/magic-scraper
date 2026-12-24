"""Public event identity from static HTML, independent of ticket offers."""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlsplit

from bs4 import Tag

from .offer_status import _visible, _visible_text
from .product_offers import _text


_EVENT_KEY = r"(?i:evento?_?id|id_?evento?)"
_EVENT_VARIABLE = re.compile(_EVENT_KEY + r"(?:[A-Z_]\w*)?")
_LITERAL = r"""(?:"[^"\\\r\n]*"|'[^'\\\r\n]*')"""
_DECLARATION = re.compile(
    rf"\s*(?://[^\r\n]*|(?:window\.|(?:var|let|const)\s+)(\w+)\s*=\s*"
    rf"({_LITERAL}|\{{[^{{}};\r\n]{{0,2048}}\}})\s*;)"
)
_PROPERTY = re.compile(rf"""\s*(['"]?)(\w+)\1\s*:\s*({_LITERAL}|true|false|null|\d+)\s*(?:,|$)""")


def _object_references(body: str) -> set[str] | None:
    """Reject partial objects, including a later spread that could replace the ID."""
    references = set()
    pos = 0
    while pos < len(body):
        prop = _PROPERTY.match(body, pos)
        if not prop:
            return None
        if re.fullmatch(_EVENT_KEY, prop[2]):
            references.add(prop[3].strip("'\""))
        pos = prop.end()
    return references


def _event_reference(soup: Tag) -> str:
    """Require agreement between an event ID property and a separate variable."""
    properties = set()
    variables = set()
    for script in soup.find_all("script", src=False, limit=100):
        if script.get("type", "").lower() not in ("", "text/javascript", "application/javascript", "module"):
            continue
        if not _visible(script.parent):
            continue
        # Read only leading literal declarations. Stop at executable statements.
        raw = (script.string or "")[:16_384]
        pos = 0
        while match := _DECLARATION.match(raw, pos):
            pos = match.end()
            key, value = match.groups()
            if not key:  # line comment
                continue
            if value.startswith("{"):
                references = _object_references(value[1:-1].strip())
                if references is None:
                    break
                properties.update(references)
            elif _EVENT_VARIABLE.fullmatch(key):
                variables.add(value[1:-1])
    if len(properties) != 1 or variables != properties:
        return ""
    code = properties.pop()
    return code if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{1,63}", code) else ""


def _image_matches(src: str, code: str) -> bool:
    try:
        media = urlsplit(src)
    except ValueError:
        return False
    if media.scheme not in ("", "http", "https"):
        return False
    filename = media.path.rsplit("/", 1)[-1]
    return bool(re.match(re.escape(code) + r"(?=[_.-])", filename, re.I))


def event_details(soup: Tag, url: str) -> dict[str, str]:
    """Return a corroborated event reference, name and venue, or an empty dict."""
    head = soup.find("head")
    if not head:
        return {}
    canonical = head.select('link[rel~="canonical" i][href]', limit=2)
    covers = head.select('meta[property="og:image"][content]', limit=2)
    if len(canonical) != 1 or len(covers) != 1:
        return {}
    try:
        if not canonical[0]["href"] or urljoin(url, canonical[0]["href"]) != url:
            return {}
        if any(
            urljoin(url, tag["content"]) != url for tag in head.select('meta[property="og:url"][content]')
        ):
            return {}
    except ValueError:
        return {}

    code = _event_reference(soup)
    if not code or not _image_matches(covers[0]["content"], code):
        return {}

    mains = soup.find_all("main", limit=2)
    if len(mains) > 1:
        return {}
    scope = mains[0] if mains else soup
    names = [_text(_visible_text(tag)) for tag in scope.find_all("h1", limit=8) if _visible(tag)]
    venues = [_text(_visible_text(tag)) for tag in scope.find_all("address", limit=8) if _visible(tag)]
    if len(names) != 1 or len(venues) != 1 or not names[0] or not venues[0]:
        return {}
    caption = f"{names[0]} {venues[0]}".casefold()
    for image in scope.select("img[alt][src]", limit=80):
        if (
            _text(image["alt"]).casefold() == caption
            and _visible(image)
            and _image_matches(image["src"], code)
        ):
            # The schema matcher treats fields containing "id" or "code" as SKU candidates.
            return {"event_reference": code, "name": names[0], "venue": venues[0]}
    return {}
