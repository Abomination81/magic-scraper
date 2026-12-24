"""Describe what a projected item code and amount actually identify."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from .offer_identity import _ASIN_PATH

# Bump when a stored offer requires re-evaluation under stricter ownership rules.
OFFER_EVIDENCE_VERSION = 2

_CODE_SCOPE = {
    "amazon_asin_url": "catalog_asin",
    "amazon_asin_label": "catalog_asin",
    "amazon_asin_confirmed": "catalog_asin",
    "selected_asin": "catalog_asin",
    "product_url_and_image": "catalog_code",
    "product_form_url_and_image": "catalog_code",
    "product_group_id": "product_group",
    "craigslist_post_url": "listing_id",
    "ebay_item_url": "listing_id",
    "url_parameter": "url_identifier",
}


def _catalog_scope(url, sku):
    if not sku:
        return None
    parts = urlsplit(url)
    host = parts.hostname or ""
    if host.startswith(("amazon.", "www.amazon.")) and (match := _ASIN_PATH.search(parts.path)):
        if match[1] == sku:
            return "catalog_asin"
    if (
        host.startswith(("ebay.", "www.ebay."))
        and (match := re.search(r"/itm/(?:[^/]+/)?(\d{9,15})/?$", parts.path))
        and match[1] == sku
    ):
        return "listing_id"
    if host.endswith(".craigslist.org") and parts.path.endswith(f"/{sku}.html"):
        return "listing_id"
    return None


def offer_scope(facts: dict, product: dict, url: str) -> dict[str, str]:
    """Keep the original fields available, including identifiers with a non-seller scope."""
    basis = facts.get("basis", {})
    sku = product.get("sku")
    code = _catalog_scope(url, sku) or _CODE_SCOPE.get(basis.get("sku"))
    if code == "url_identifier" and sku:
        observations = facts.get("observations", {}).get("sku", {})
        if any(observations.get(source) == sku for source in ("json_ld", "microdata", "open_graph")):
            code = "page_code"
    if not code:
        code = "page_code" if facts.get("sku") else "missing"
    price = "listed" if facts.get("price") else "missing"
    if facts.get("price_excluded") == "discontinued":
        price = "sale_ended"
    elif facts.get("minimum_offer", {}).get("scope") == "merchants":
        price = "merchant_minimum"
    elif basis.get("price") in ("range_minimum", "displayed_from"):
        price = "starting_price"
    elif facts.get("unselected_offers") or basis.get("price") == "linked_offer":
        price = "multiple_offers"
    elif basis.get("price") == "verified_sale":
        price = "sale"
    return {"identifier": code, "price": price}
