"""Offline review suggestions from a product's own HTML. No requests or product records."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from urllib.parse import SplitResult, parse_qsl, unquote, urlsplit

from lxml import etree, html


@dataclass(frozen=True)
class CanonicalSuggestion:
    url: str
    declaration: str
    identifier: str


def _navigation_only(query: str, fragment: str) -> bool:
    # Dropping a seller, language, variant or unknown parameter can change the item.
    if fragment and not re.fullmatch(r"start=\d+", fragment):
        return False
    pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True, max_num_fields=20)
    params = dict(pairs)
    if len(params) != len(pairs):
        return False
    allowed = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "cgid"}
    if "utm_medium" in params and "utm_source" in params:
        if params.get("cid") == params["utm_medium"] + ":" + params["utm_source"]:
            allowed.add("cid")
    return params.keys() <= allowed


def _address(raw: str, source: SplitResult) -> str | None:
    if not raw or re.search(r"[\s\\?#\x00-\x1f]", raw):
        return None
    if raw.startswith("/") and not raw.startswith("//"):
        raw = f"{source.scheme}://{source.netloc}{raw}"
    target = urlsplit(raw)
    if (target.scheme, target.netloc) != (source.scheme, source.netloc):
        return None
    path = unquote(target.path)
    if not re.fullmatch(r"/[\w./-]+", path) or re.search(r"%2f", target.path, re.I):
        return None
    if any(part in {"", ".", ".."} for part in path.split("/")[1:]):
        return None
    return raw


def _selected_product(
    document: html.HtmlElement, source: SplitResult, scope: html.HtmlElement, item_id: str
) -> CanonicalSuggestion | None:
    """A parent page can also declare its selected SKU's direct URL."""
    selected = scope.get("data-pid")
    scripts = document.xpath('//script[@type="application/ld+json" and not(@src)]')
    if (
        not selected
        or len(scripts) != 1
        or not re.fullmatch(re.escape(item_id) + r"-[A-Za-z0-9-]{1,64}", selected)
    ):
        return None
    product = json.loads(scripts[0].text or "")
    if not isinstance(product, dict) or product.get("@type") != "Product":
        return None
    if product.get("productID") != selected or product.get("sku") != selected:
        return None
    offers = product.get("offers")
    if isinstance(offers, list) and len(offers) == 1:
        offers = offers[0]
    raw = product.get("url")
    if not isinstance(raw, str) or not isinstance(offers, dict) or offers.get("@type") != "Offer":
        return None
    if offers.get("url") != raw or offers.get("sku", selected) != selected:
        return None
    address = _address(raw, source)
    if address:
        stem, _, extension = source.path.rpartition(item_id)
        if unquote(urlsplit(address).path) == stem + selected + extension:
            return CanonicalSuggestion(address, "Product.url + Offer.url", selected)
    return None


def _declared(document: html.HtmlElement, source: SplitResult) -> tuple[CanonicalSuggestion, ...]:
    links = document.xpath('/html/head/link[@rel="canonical"] | /html/body/link[@rel="canonical"]')
    if len(links) != 1 or links[0].get("hreflang") or document.xpath("//base[@href]"):
        return ()
    address = _address(links[0].get("href", ""), source)
    if not address:
        return ()
    og = document.xpath('/html/head/meta[@property="og:url"] | /html/body/meta[@property="og:url"]')
    if any(_address(tag.get("content", ""), source) != address for tag in og):
        return ()
    path = urlsplit(address).path
    changed = path != source.path or bool(source.query)
    if match := re.fullmatch(r"/dp/([A-Z0-9]{10})", source.path):
        # A family canonical can name the parent while the page shows a different variant.
        asin = match[1]
        controls = document.xpath('//input[@name="ASIN"]/@value')
        details = document.xpath('//tr[th[normalize-space(.)="ASIN"]]/td')
        if set(controls) != {asin} or {td.text_content().strip() for td in details} != {asin}:
            return ()
        if re.fullmatch(r"/\w+(?:-\w+){2,}" + source.path, unquote(path)):
            return (CanonicalSuggestion(address, "link[rel=canonical]", asin),)
        return ()

    scopes = document.xpath(
        '//*[@itemtype="https://schema.org/Product" or @itemtype="http://schema.org/Product"]'
    )
    if len(scopes) != 1:
        return ()
    scope = scopes[0]
    ids = {el.get("content") or el.text_content().strip() for el in scope.xpath('.//*[@itemprop="sku"]')}
    for value in scope.xpath(".//text()[not(parent::script or parent::style)]"):
        if match := re.fullmatch(r"(?:SKU\s*:?|Item\s*#)\s*([A-Za-z0-9-]{4,64})", value.strip(), re.I):
            ids.add(match[1])
    if len(ids) != 1:
        return ()
    item_id = ids.pop()
    if not re.fullmatch(r"[A-Za-z0-9-]{4,64}", item_id):
        return ()
    suffix = r"[/_-]" + re.escape(item_id) + r"(?:\.html?)?$"
    if not re.search(suffix, source.path) or not re.search(suffix, path):
        return ()
    if path != source.path:
        # Require the same listing route and an independent page-level declaration.
        if not og or path.rpartition("/")[0] != source.path.rpartition("/")[0]:
            return ()
        if not path.endswith("_" + item_id) or not source.path.endswith("_" + item_id):
            return ()
        return (CanonicalSuggestion(address, "link[rel=canonical] + og:url", item_id),)
    suggestions = (CanonicalSuggestion(address, "link[rel=canonical]", item_id),) if changed else ()
    if selected := _selected_product(document, source, scope, item_id):
        suggestions += (selected,)
    return suggestions


def suggest_product_canonicals(url: str, markup: str) -> tuple[CanonicalSuggestion, ...]:
    """Inspect supplied HTML for same-origin, identity-checked URLs for manual review only."""
    try:
        source = urlsplit(url)
        if source.scheme != "https" or not source.hostname or source.netloc != source.hostname:
            return ()
        if not _navigation_only(source.query, source.fragment):
            return ()
        document = html.document_fromstring(markup, parser=html.HTMLParser(no_network=True))
        return _declared(document, source)
    except (ValueError, RecursionError, etree.ParserError):
        return ()
