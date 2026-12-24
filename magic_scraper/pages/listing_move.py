"""Verify a single replacement listing against the original product, never just the status."""

from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup

from ..models import Observation
from ..page_extract import Page, absolute
from ..urls import origin


def _code(value: str) -> str:
    return re.sub(r"[-_./ ]", "", value).casefold()


def _identity(url: str) -> tuple[str, str] | None:
    parts = urlsplit(url).path.rstrip("/").split("/")
    if len(parts) < 3:
        return None
    slug = parts[-2].lower()
    filename = re.sub(r"\.html?$", "", parts[-1], flags=re.I)
    item = unquote(filename)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.\-/]{3,79}", item):
        return None
    if not re.search(r"\d{3}", item) or len(_code(item)) < 5:
        return None
    # A descriptive product slug must survive the move, including size or model suffixes.
    if "-" not in slug or not re.fullmatch(r"[a-z0-9]+(?:[.-][a-z0-9]+)+", slug):
        return None
    return slug, _code(item)


def matches_location(original: str, candidate: str) -> bool:
    if not candidate or len(candidate) > 8000 or origin(original) != origin(candidate):
        return False
    target = urlsplit(candidate)
    if target.query or target.fragment or target.path == urlsplit(original).path:
        return False
    identity = _identity(original)
    return bool(identity and identity == _identity(candidate))


def replacement(original: str, obs: Observation, supplied: str) -> str:
    """Consider only an explicit candidate or a unique first-party canonical link."""
    if obs.state != "not_found" or obs.status_code not in (404, 410) or obs.truncated:
        return ""
    if origin(original) != origin(obs.url) or not _identity(original):
        return ""
    if supplied:
        candidate = absolute(supplied, obs.url)
    else:
        if "html" not in obs.headers.get("content-type", "").lower():
            return ""
        # Only look in the document head. Never use product recommendations on an error page.
        head = re.split(r"</head\s*>|<body\b", obs.body[:65_536], maxsplit=1, flags=re.I)[0]
        links = BeautifulSoup(head, "lxml").select('head link[rel~="canonical" i][href]', limit=2)
        if len(links) != 1:
            return ""
        candidate = absolute(links[0]["href"], obs.url)
    if candidate == obs.url or not matches_location(original, candidate):
        return ""
    return candidate


def verified_product(page: Page, original: str) -> bool:
    identity = _identity(original)
    products = page.sections.get("product_details", [])
    evidence = page.sections.get("product_evidence", [])
    if not identity or len(products) != 1 or len(evidence) != 1:
        return False
    slug, code = identity
    item = products[0]
    if _code(str(item.get("sku", ""))) != code or "sku" in evidence[0].get("conflicts", ()):
        return False
    name = re.sub(r"[^a-z0-9.]+", "-", str(item.get("name", "")).lower()).strip("-")
    if name != slug:
        return False
    # The destination URL can supply an inferred SKU, so it cannot vouch for itself.
    observed = evidence[0].get("observations", {}).get("sku", {})
    return any(
        source in ("json_ld", "microdata", "visible", "visible_text", "sku_attribute")
        and _code(str(value)) == code
        for source, value in observed.items()
    )


def homepage_candidate(original: str, obs: Observation, supplied: str, sku: str) -> str:
    """A merchant may remove category prefixes and redirect the former route to its home."""
    if not supplied or not sku or obs.state != "accessible" or obs.status_code != 200 or obs.truncated:
        return ""
    before, arrived = urlsplit(original), urlsplit(obs.url)
    if before.scheme != "https" or origin(original) != origin(obs.url):
        return ""
    if arrived.path not in ("", "/") or any((before.query, before.fragment, arrived.query, arrived.fragment)):
        return ""
    if "html" not in obs.headers.get("content-type", "").lower():
        return ""
    components = before.path.strip("/").split("/")
    slug = components[-1]
    # Never discard an item number, query selection or a model code in a parent route.
    if len(components) < 2 or not all(
        re.fullmatch(r"[a-z]+(?:-[a-z]+)*", group) for group in components[:-1]
    ):
        return ""
    if len(slug) < 18 or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+){3,}", slug):
        return ""
    candidate = before._replace(path="/" + slug).geturl()
    return candidate if supplied == candidate else ""


def confirms_sku(page: Page, sku: str) -> bool:
    products = page.sections.get("product_details", [])
    evidence = page.sections.get("product_evidence", [])
    if len(products) != 1 or len(evidence) != 1 or not sku or products[0].get("sku") != sku:
        return False
    observed = evidence[0].get("observations", {}).get("sku", {})
    return not evidence[0].get("conflicts") and any(
        source in ("json_ld", "microdata", "visible", "visible_text", "sku_attribute") and value == sku
        for source, value in observed.items()
    )


def verified_short_route(page: Page, obs: Observation, sku: str) -> bool:
    """Cross-check the supplied SKU with the destination's canonical URL and exact heading."""
    from unicodedata import normalize
    from ..product_offers import _inside_offer

    if not confirms_sku(page, sku) or not obs.body or obs.truncated:
        return False
    canonicals = [
        link["url"]
        for link in page.sections.get("links", [])
        if link.get("kind") == "link" and "canonical" in link.get("rel", [])
    ]
    if canonicals != [obs.url]:
        return False
    soup = BeautifulSoup(obs.body, "lxml")
    headings = soup.find_all("h1", limit=2)
    if len(headings) != 1 or not _inside_offer(headings[0]):
        return False
    name = " ".join(headings[0].get_text(" ", strip=True).split())
    if not name or name not in page.sections.get("text", []):
        return False
    folded = "".join(c for c in normalize("NFD", name.casefold()) if not 0x300 <= ord(c) <= 0x36F)
    if not folded.isascii():
        return False
    return "/" + re.sub("[^a-z0-9]+", "-", folded).strip("-") == urlsplit(obs.url).path
