"""Bind a user-supplied GTIN to one structured product before releasing projected rows."""

from __future__ import annotations

from decimal import Decimal
import re

from bs4 import NavigableString

from .offer_labels import owns_label
from .product_offers import _amount, _inside_offer, _matches_visible_price, _visible_price_node

_LENGTHS = (8, 12, 13, 14)
_MARKS = ("gtin", *(f"gtin{n}" for n in _LENGTHS))
_REFERENCE = re.compile(r"^(?:MSRP|RRP|PVPr|recommended retail price)[:*]?$", re.I)
_SALE = re.compile(r"^(?:sale price|preço de saldo|preço promocional)[:*]?$", re.I)


def valid_gtin(value: object) -> bool:
    if not isinstance(value, str) or len(value) not in _LENGTHS or not value.isascii() or not value.isdigit():
        return False
    total = sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(reversed(value)))
    return total > 0 and total % 10 == 0


def same_gtin(first: object, second: object) -> bool:
    """Compare validated GTINs in the GS1 14-digit representation. Never pad a seller SKU."""
    return valid_gtin(first) and valid_gtin(second) and first.zfill(14) == second.zfill(14)


def _structured_item(entries, sku):
    products = []
    for obj in entries:
        if not isinstance(obj, dict):
            continue
        if obj.get("mainEntity") or obj.get("hasVariant") or obj.get("@graph"):
            return None
        types = obj.get("@type")
        if not isinstance(types, str):
            return None
        if types.rsplit("/", 1)[-1] in ("Product", "ProductGroup"):
            products.append(obj)
    if len(products) != 1:
        return None
    item = products[0]
    if item["@type"].rsplit("/", 1)[-1] != "Product" or not sku or item.get("sku") != sku:
        return None
    offer = item.get("offers", {})
    if isinstance(offer, list) and len(offer) == 1:
        offer = offer[0]
    if not isinstance(offer, dict) or offer.get("sku", sku) != sku or offer.get("offers"):
        return None
    if offer.get("@type", "Offer") not in ("Offer", "https://schema.org/Offer", "http://schema.org/Offer"):
        return None
    codes = set()
    for node in (item, offer):
        for key in _MARKS:
            if key not in node:
                continue
            code = node[key]
            if not valid_gtin(code) or (key != "gtin" and len(code) != int(key[4:])):
                return None
            codes.add(code)
    if len(codes) != 1:
        return None
    return codes.pop(), offer


def _on_sale(block, pattern, expected, currency, sku):
    labels = block.find_all(string=pattern, limit=2)
    if len(labels) != 1 or type(labels[0]) is not NavigableString:
        return False
    label = labels[0].parent
    # An accessible label can name a price, but its amount and unit must be visible.
    if not _visible_price_node(label, accessible_label=True) or not owns_label(label, sku, descendants=True):
        return False
    amount = label.find_next_sibling()
    return amount is not None and _matches_visible_price(amount, expected, currency, sku=sku)


def _record_labeled_prices(scope, product, evidence, observations, code, offer) -> None:
    """Capture a labeled pair without resolving a conflict merely on visual similarity."""
    if evidence.get("conflicts") != ["price"] or evidence.get("price") != "json_ld":
        return
    sku = product.get("sku")
    prices = observations.get("price", {})
    units = observations.get("price_currency", {})
    unit = product.get("price_currency")
    if not unit or set(units.values()) != {unit} or not {"open_graph", "json_ld"} <= units.keys():
        return
    if "open_graph" not in prices or not product.get("price") or offer.get("priceValidUntil"):
        return
    sale = Decimal(product["price"])
    reference = Decimal(prices["open_graph"])
    if not 0 < sale < reference or any(Decimal(v) != sale for k, v in prices.items() if k != "open_graph"):
        return
    if _amount(offer.get("price")) != product["price"] or offer.get("priceCurrency") != unit:
        return
    document = scope.find_parent("html") or scope
    tags = document.select(
        'meta[property="og:price:amount" i], meta[property="product:price:amount" i],meta[property="og:price" i],meta[property="product:sale_price:amount" i]',
        limit=2,
    )
    if len(tags) != 1 or tags[0].get("property", "").lower() != "og:price:amount":
        return
    headings = scope.find_all("h1", limit=2)
    if (
        len(headings) != 1
        or not _inside_offer(headings[0])
        or headings[0].get_text(" ", strip=True) != product.get("name")
    ):
        return
    panel = headings[0].find_parent(["section", "article", "product-info", "main"])
    if not panel:
        return
    blocks = panel.select(".on-sale", limit=2)
    if len(blocks) != 1 or not _inside_offer(blocks[0]):
        return
    # Require both identifiers on the same product panel, outside recommendations.
    for key in (code, sku):
        token = re.compile(r"(?<![\w.-])" + re.escape(key) + r"(?![\w.-])")
        matches = panel.find_all(string=token, limit=12)
        if not any(len(t) <= 150 and _inside_offer(t.parent) for t in matches):
            return
    if _on_sale(blocks[0], _REFERENCE, reference, unit, sku) and _on_sale(blocks[0], _SALE, sale, unit, sku):
        evidence["labeled_prices"] = {
            "gtin": code,
            "reference": prices["open_graph"],
            "sale": product["price"],
            "currency": unit,
        }


_LABEL = re.compile(
    r"^\s*(?:GTIN(?:-?(?:8|12|13|14))?|EAN(?:-?13)?|UPC(?:-A)?)\s*[:#]?\s*([0-9]{8,14})\s*$", re.I
)


def note_gtin_evidence(scope, product, evidence, observations, entries) -> None:
    """Only a selected product can attest to a trade-item code."""
    sku = product.get("sku")
    if not sku or observations.get("sku", {}).get("json_ld") != sku or "sku" in evidence.get("conflicts", ()):
        return
    item = _structured_item(entries, sku)
    if not item:
        return
    code, offer = item
    props = scope.select(
        '[itemprop~="gtin" i],[itemprop~="gtin8" i],[itemprop~="gtin12" i],[itemprop~="gtin13" i],[itemprop~="gtin14" i]',
        limit=20,
    )
    lines = scope.find_all(string=_LABEL, limit=20)
    if len(props) == 20 or len(lines) == 20:
        return
    for n in props:
        if _inside_offer(n) and (n.get("content") or n.get_text(strip=True)) != code:
            evidence["gtin_conflict"] = True
            return
    if any(_inside_offer(t.parent) and _LABEL.fullmatch(t)[1] != code for t in lines):
        evidence["gtin_conflict"] = True
        return
    evidence["gtin"] = code
    _record_labeled_prices(scope, product, evidence, observations, code, offer)


def check_gtin(sections, expected: str) -> str:
    facts = sections.get("product_evidence", [])
    if len(sections.get("product_details", [])) != 1 or len(facts) != 1:
        return "unverified"
    fact = facts[0]
    observations = fact.get("observations", {})
    if not fact.get("gtin"):
        return "unverified"
    if fact["gtin"] != expected:
        return "mismatch"
    pair = fact.get("labeled_prices", {})
    if fact.get("conflicts") == ["price"] and pair.get("gtin") == expected:
        # Keep the full raw Open Graph value for audit, separately from actual offer prices.
        observations["reference_price"] = {
            "open_graph": observations["price"].pop("open_graph"),
            "visible": pair["reference"],
        }
        observations["price"].setdefault("visible_text", pair["sale"])
        fact.pop("conflicts")
        fact.setdefault("basis", {})["price"] = "verified_sale"
    return "verified"
