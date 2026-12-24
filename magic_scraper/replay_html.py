"""Private snapshot preparation for offline, non-executable HTML parsing."""

import json
import re

from bs4 import BeautifulSoup, Comment

from .keychain_results import encode
from .offer_prices import _VARIANT_STATE, _unique_object
from .page_events import _DECLARATION, _EVENT_VARIABLE, _object_references
from .page_hydration import MAX_TOTAL_HYDRATION_BYTES, _WINDOW_STATE_PATTERNS
from .page_products import _DETAIL_LAYER
from .urls import SECRET, safe_url

PRIVATE = re.compile(r"csrf|xsrf|nonce|authenticity|viewstate|captcha", re.I)
_PUBLIC_CONTROL = re.compile(
    r"asin|product_?id|sku|items\[0\.base\]\[(?:asin|customerVisiblePrice\]\[(?:amount|currencyCode|displayString))\]",
    re.I,
)


def _public_string(value):
    if value.lstrip().lower().startswith(("javascript:", "data:text/html")):
        return ""
    if ("@" in value and re.match(r"^\s*(?:https?:)?//", value, re.I)) or (
        ("?" in value or "#" in value) and "=" in value
    ):
        return safe_url(value)
    return value


def _public_data(data):
    if isinstance(data, dict):
        return {k: _public_data(v) for k, v in data.items() if not SECRET.search(k) and not PRIVATE.search(k)}
    if isinstance(data, list):
        return [_public_data(v) for v in data]
    return _public_string(data) if isinstance(data, str) else data


def _declarations(text):
    """Keep product and event literals used by the extractors, never the enclosing program."""
    result = []
    pos = 0
    while match := _DECLARATION.match(text, pos, 16384):
        pos = match.end()
        key, value = match.groups()
        if not key or SECRET.search(key) or PRIVATE.search(key):
            continue
        if value.startswith("{"):
            ids = _object_references(value[1:-1].strip())
            # Event extraction reads only these IDs. Sibling properties can hold
            # unrelated visitor data under arbitrary names.
            for event_id in sorted(ids or ()):
                if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{1,63}", event_id):
                    result.append('var publicEvent = {"eventId":' + encode(event_id) + "};")
        elif _EVENT_VARIABLE.fullmatch(key) and re.fullmatch(r"[A-Za-z0-9_-]{2,64}", value[1:-1]):
            result.append(match[0].strip())
    decoder = json.JSONDecoder()
    if "__" in text and len(text) <= MAX_TOTAL_HYDRATION_BYTES:
        for _, pattern in _WINDOW_STATE_PATTERNS:
            if match := pattern.search(text):
                try:
                    state, _ = decoder.raw_decode(text, match.end())
                    result.append(match[0] + encode(_public_data(state)) + ";")
                except (ValueError, RecursionError):
                    continue
    if "dataLayer" in text and '"ecommerce"' in text:
        budget = 2_000_000
        for match in _DETAIL_LAYER.finditer(text):
            budget -= min(100_000, len(text) - match.end())
            if budget < 0:
                break
            try:
                event, end = decoder.raw_decode(text[match.end() : match.end() + 100_000])
                suffix = text[match.end() + end : match.end() + end + 64].lstrip()
                if suffix and not suffix.startswith((";", ")")):
                    continue
                for row in event if isinstance(event, list) else [event]:
                    if isinstance(row, dict) and isinstance(row.get("ecommerce"), dict):
                        offer = {"event": row.get("event"), "ecommerce": _public_data(row["ecommerce"])}
                        result.append("dataLayer.push(" + encode(offer) + ");")
            except (ValueError, RecursionError):
                continue
    return "\n".join(result).replace("<", r"\u003c")


def public_html(html):
    """Omit form state and executable script bodies. Keep public structured data inert."""
    soup = BeautifulSoup(html, "lxml")
    for comment in soup.find_all(string=lambda t: isinstance(t, Comment)):
        # Keep a boundary between adjacent text nodes without retaining comment contents.
        comment.replace_with(Comment(" "))
    for node in soup.find_all(True):
        attrs = node.attrs
        if node.name == "script":
            mime = (attrs.get("type") or "").lower().split(";")[0].strip()
            text = node.string or ""
            node.clear()
            if mime in ("application/json", "application/ld+json") or attrs.get("id") in (
                "__NEXT_DATA__",
                "__NUXT_DATA__",
            ):
                try:
                    data = json.loads(text.rstrip().removesuffix(";"))
                    node.string = encode(_public_data(data)).replace("<", r"\u003c")
                except (ValueError, RecursionError):
                    # Never persist an unparseable script verbatim.
                    pass
            elif mime == "a-state" and len(text) <= 65536 and "src" not in attrs:
                try:
                    label = json.loads(attrs.get("data-a-state", ""), object_pairs_hook=_unique_object)
                    if label == _VARIANT_STATE:
                        state = json.loads(text, object_pairs_hook=_unique_object)
                        dimensions = state["sortedDimValuesForAllDims"]
                        public = _public_data(dimensions)
                        for name, variants in dimensions.items():
                            for idx, variant in enumerate(variants):
                                for slot_idx, slot in enumerate(variant.get("slots", [])):
                                    key = slot["metaData"]["key"]
                                    public[name][idx]["slots"][slot_idx]["metaData"]["key"] = (
                                        "olp" if key == "olp" else ""
                                    )
                        node.string = encode({"sortedDimValuesForAllDims": public}).replace("<", r"\u003c")
                except (ValueError, TypeError, IndexError, AttributeError, KeyError, RecursionError):
                    pass
            elif text and "src" not in attrs:
                if literals := _declarations(text):
                    node.string = literals
        if node.name == "textarea":
            node.clear()
        if node.name in ("input", "button", "option", "select"):
            for key in ("value", "selected", "checked"):
                if (
                    key == "value"
                    and node.name == "input"
                    and (attrs.get("type") or "").lower() == "hidden"
                    and _PUBLIC_CONTROL.fullmatch(attrs.get("name", ""))
                    and len(attrs.get(key, "")) <= 100
                ):
                    continue
                attrs.pop(key, None)
        if node.name == "meta" and (
            SECRET.search(str(attrs.get("name"))) or PRIVATE.search(str(attrs.get("name")))
        ):
            attrs.pop("content", None)
        for key, value in list(attrs.items()):
            if (
                key.startswith("on")
                or key in ("srcdoc", "hx-headers", "data-hx-headers")
                or PRIVATE.search(key)
                or SECRET.search(key)
            ):
                del attrs[key]
            elif isinstance(value, str):
                if value.lstrip().startswith(("{", "[")):
                    try:
                        obj = json.loads(value)
                        if key == "data-a-state" and obj == _VARIANT_STATE:
                            continue
                        scrubbed = _public_data(obj)
                        if scrubbed != obj:
                            attrs[key] = encode(scrubbed)
                    except (ValueError, RecursionError):
                        if SECRET.search(value) or PRIVATE.search(value):
                            del attrs[key]
                else:
                    attrs[key] = _public_string(value)
    return str(soup)
