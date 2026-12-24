"""Confirm displayed prices against the selected product's offer or cart fields."""

from decimal import Context, Decimal, ROUND_HALF_UP
import json
import re
from urllib.parse import parse_qsl, urlsplit

from bs4 import NavigableString, Tag

from .offer_identity import selected_asin
from .offer_labels import owns_label
from .offer_status import _visible, _visible_text
from .product_offers import _amount, _inside_offer, _node_text, _offer_price, _text


_OFFER_MINIMUM = re.compile(
    r"([1-9][0-9]{0,4}) (?:opzioni da|Optionen ab) ((?:0|[1-9][0-9]{0,7}),[0-9]{2}) (€|EUR|USD)"
)
_VARIANT_STATE = {"key": "desktop-twister-sort-filter-data"}
_AMAZON_HOST = re.compile(r"(?:www\.)?amazon\.(?:[a-z]{2,4}|(?:co|com)\.[a-z]{2})")
_PRODUCT_PATH = re.compile(r"/(?:-/[a-z]{2}/)?(?:[^/]+/)?(?:dp|gp/product)/([A-Z0-9]{10})/?")
_OTHER_PRICE = re.compile(
    r"basisprice|a-text-price|strike|coupon|voucher|installment|subscription|member-price|"
    r"offscreen|aok-hidden|a-hidden|sr-only|line-through|list-price|reference-price",
    re.I,
)


def _unique_object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate variant state key")
    return data


def item_currency(index, sku, price):
    """Read a unit from a matching item event. A bare dollar sign is ambiguous."""
    units = set()
    for node in index.select("[data-gtmdata]", limit=32):
        raw = node.get("data-gtmdata", "")
        if not raw or len(raw) > 16_384 or not _inside_offer(node):
            continue
        try:
            item = json.loads(raw, object_pairs_hook=_unique_object, parse_float=str)
        except (ValueError, RecursionError):
            continue
        if not isinstance(item, dict) or item.get("item_id") != sku:
            continue
        amount = str(item.get("price", ""))
        unit = item.get("currency")
        if (
            re.fullmatch(r"[0-9]{1,18}(?:\.[0-9]{1,6})?", amount)
            and Decimal(amount) == Decimal(price)
            and isinstance(unit, str)
            and re.fullmatch("[A-Z]{3}", unit)
        ):
            units.add(unit)
    return units.pop() if len(units) == 1 else ""


def _offer_minimum(data):
    if data["offerType"] != "newOffer" or data["displayBlank"] is not False:
        return {}
    message, raw = data["olpMessage"], data["priceWithoutCurrencySymbol"]
    if not isinstance(message, str) or len(message) > 100 or not isinstance(raw, str):
        return {}
    match = _OFFER_MINIMUM.fullmatch(" ".join(message.split()))
    if not match or not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,20})?", raw):
        return {}
    # Currency conversion can leave many extra digits in the numeric field.
    amount = match[2].replace(",", ".")
    rounded = Decimal(raw).quantize(Decimal("0.01"), context=Context(rounding=ROUND_HALF_UP))
    if rounded <= 0 or rounded != Decimal(amount):
        return {}
    return {
        "marketplace_minimum": amount,
        "marketplace_currency": "EUR" if match[3] == "€" else match[3],
        "marketplace_offer_count": int(match[1]),
    }


def _selected_minimum(dimensions, sku):
    if not isinstance(dimensions, dict) or not 1 <= len(dimensions) <= 8:
        return {}
    minimum = {}
    for options in dimensions.values():
        if not isinstance(options, list) or len(options) > 128:
            return {}
        selected = [v for v in options if v["dimensionValueState"] == "SELECTED"]
        if len(selected) != 1 or selected[0]["defaultAsin"] != sku:
            return {}
        variant = selected[0]
        slots = variant.get("slots", [])
        if not isinstance(slots, list) or len(slots) > 16:
            return {}
        offers = [s for s in slots if s["metaData"]["key"] == "olp"]
        if not offers:
            continue
        if len(offers) != 1 or variant["slotsFetched"] is not True:
            return {}
        candidate = _offer_minimum(offers[0]["displayData"])
        if not candidate or (minimum and minimum != candidate):
            return {}
        minimum = candidate
    return minimum


def marketplace_minimum(scope, url, sku):
    """Read a selected variant's new-offer minimum independently of price and stock."""
    if not isinstance(scope, Tag) or not isinstance(sku, str) or not re.fullmatch("[A-Z0-9]{10}", sku):
        return {}
    if not isinstance(url, str) or len(url) > 8192:
        return {}
    try:
        source = urlsplit(url)
    except ValueError:
        return {}
    if source.scheme not in ("http", "https") or not _AMAZON_HOST.fullmatch(source.netloc.lower()):
        return {}
    if not re.search(r"/(?:dp|gp/product)/[A-Z0-9]{10}(?:/|$)", source.path):
        return {}
    panels = scope.select("#twister_feature_div", limit=2)
    if len(panels) != 1 or panels[0].get("data-csa-c-asin", sku) != sku or not _inside_offer(panels[0]):
        return {}
    # Resolve against the origin so an empty canonical cannot inherit the requested ASIN.
    if selected_asin(scope, f"{source.scheme}://{source.netloc}/", landing=None) != sku:
        return {}
    bases = scope.select('#buybox form#addToCart input[name="items[0.base][asin]"]', limit=3)
    if len(bases) > 2 or any(n.get("value") != sku for n in bases):
        return {}
    scripts = panels[0].select(':scope > script[type="a-state"][data-a-state]', limit=17)
    if len(scripts) > 16:
        return {}
    payload = None
    try:
        for script in scripts:
            label = script["data-a-state"]
            if len(label) > 256:
                return {}
            if json.loads(label, object_pairs_hook=_unique_object) != _VARIANT_STATE:
                continue
            if payload is not None or script.has_attr("src"):
                return {}
            payload = script.string
            if not payload or len(payload) > 65536:
                return {}
        if payload is None:
            return {}
        state = json.loads(payload, object_pairs_hook=_unique_object)
        return _selected_minimum(state["sortedDimValuesForAllDims"], sku)
    except (KeyError, TypeError, ValueError, RecursionError):
        return {}


def buybox_price(scope, sku):
    """Use the formatted customer price, not the unrounded currency conversion."""
    if scope is None or not sku:
        return {}
    forms = scope.select("#buybox form#addToCart", limit=2)
    if len(forms) != 1:
        return {}
    form = forms[0]

    def customer_price(name):
        key = f"items[0.base][customerVisiblePrice][{name}]"
        inputs = form.find_all("input", attrs={"name": key}, limit=2)
        return _text(inputs[0].get("value")) if len(inputs) == 1 else ""

    # A used-only form repeats the base item identifier inside its purchase panel.
    identities = form.select('input[name="items[0.base][asin]"], input[name="ASIN"]')
    if not any(n["name"] == "items[0.base][asin]" for n in identities) or any(
        n.get("value") != sku for n in identities
    ):
        return {}
    cores = form.select("#corePrice_feature_div", limit=2)
    selector = ".apex-pricetopay-value > .a-offscreen"
    displayed = []
    if not cores:
        # The used offer has a separate featured-price widget outside the cart.
        offers = form.select("#usedOnlyBuybox #usedBuySection .offer-price")
        displayed = [_node_text(n) for n in offers if _inside_offer(n) and _node_text(n)]
        if not displayed:
            return {}
        cores = scope.select("#apex_desktop #corePriceDisplay_desktop_feature_div", limit=2)
        selector = "#apex-pricetopay-accessibility-label"
    if len(cores) != 1 or cores[0].get("data-csa-c-asin") != sku:
        return {}
    labels = cores[0].select(selector, limit=2)
    if len(labels) != 1 or not _inside_offer(labels[0]):
        return {}
    currency = customer_price("currencyCode")
    display = customer_price("displayString")
    amount = _amount(display)
    if not re.fullmatch("[A-Z]{3}", currency) or not re.fullmatch(r"\d+(?:\.\d{1,2})?", amount):
        return {}
    if Decimal(amount) <= 0:
        return {}
    prices = {Decimal(amount)}
    if not all(_offer_price(text, currency, prices) for text in (display, _node_text(labels[0]), *displayed)):
        return {}
    return {"price": amount, "price_currency": currency}


def _panel_canonical(soup, url, sku) -> str:
    if not isinstance(url, str) or len(url) > 8192 or not isinstance(sku, str):
        return ""
    try:
        source = urlsplit(url)
        if source.scheme not in ("http", "https") or not _AMAZON_HOST.fullmatch(source.netloc.lower()):
            return ""
        links = soup.select('head > link[rel~="canonical" i]', limit=2)
        if len(links) != 1:
            return ""
        canonical = urlsplit(links[0].get("href", ""))
    except ValueError:
        return ""
    if (canonical.scheme, canonical.netloc) != (source.scheme, source.netloc):
        return ""
    for location in (source, canonical):
        match = _PRODUCT_PATH.fullmatch(location.path)
        if not match or (location is source and match[1] != sku):
            return ""
        for key, value in parse_qsl(location.query, keep_blank_values=True):
            if key.casefold() in ("asin", "sku", "variant", "selectedasin") and value != match[1]:
                return ""
    return match[1]


def _panel_amount(panel, sku, desktop):
    if panel.get("data-csa-c-asin") != sku:
        return ""
    prices = panel.select(".apex-pricetopay-value", limit=2)
    if len(prices) != 1 or not _visible(price := prices[0]) or "a-price" not in price.get("class", []):
        return ""
    for node in (price, *price.parents):
        if (
            node.name == "strike"
            or node.has_attr("data-a-strike")
            or node.get("data-csa-c-buying-option-type", "NEW") != "NEW"
            or _OTHER_PRICE.search(" ".join(node.get("class", [])) + " " + node.get("id", ""))
            or re.search(r"line-through|opacity\s*:\s*0\b", node.get("style", ""), re.I)
        ):
            return ""

    # The formatted digits are hidden from screen readers because a separate label reads them.
    children = price.find_all(True, recursive=False, limit=3)
    if len(children) != 2 or any(s.strip() for s in price.find_all(string=True, recursive=False)):
        return ""
    label, digits = children
    if label.get("class") != ["a-offscreen"] or label.find(True) or not _visible(label):
        return ""
    if digits.name != "span" or digits.attrs != {"aria-hidden": "true"}:
        return ""
    parts = digits.find_all(True, limit=5)
    expected = ("a-price-symbol", "a-price-whole", "a-price-decimal", "a-price-fraction")
    if len(parts) != len(expected) or any(
        node.name != "span" or node.attrs != {"class": [name]} for node, name in zip(parts, expected)
    ):
        return ""
    shown = digits.get_text(strip=True)
    if not re.fullmatch(r"€(?:0|[1-9][0-9]{0,7})[.,][0-9]{2}", shown):
        return ""
    text = label.get_text(strip=True)
    if desktop:
        labels = panel.select("#apex-pricetopay-accessibility-label", limit=2)
        if len(labels) != 1 or labels[0].parent is not price.parent or not _visible(labels[0]):
            return ""
        if text and text != shown:
            return ""
        text = re.sub(r" with [1-9][0-9]? percent savings$", "", labels[0].get_text(strip=True))
    return _amount(shown) if text == shown else ""


def panel_price(soup, url, sku, *, evidence=None):
    """Preserve conflicting amounts as review evidence only, never as an active price."""
    if not isinstance(soup, Tag) or not (canonical := _panel_canonical(soup, url, sku)) or soup.find("form"):
        return {}
    root = soup.find("main") or soup.find("body")
    if not root:
        return {}
    panels = []
    for key in ("productTitle", "corePriceDisplay_desktop_feature_div", "corePrice_feature_div"):
        nodes = soup.find_all(id=key, limit=2)
        if len(nodes) != 1 or nodes[0].parent is not root:
            return {}
        panels.append(nodes[0])
    title, desktop, offer = panels
    if not _visible_text(title):
        return {}
    markers = soup.select("[data-csa-c-asin], [data-asin], [data-sku], [data-variant-id]", limit=33)
    if len(markers) > 32 or any(
        node.get(key, sku) != sku
        for node in markers
        for key in ("data-csa-c-asin", "data-asin", "data-sku", "data-variant-id")
    ):
        return {}
    if soup.select_one('#addToCart, input[name="ASIN" i], input[name^="items[0.base]" i]'):
        return {}
    amount = _panel_amount(desktop, sku, desktop=True)
    if not amount or Decimal(amount) <= 0 or _panel_amount(offer, sku, desktop=False) != amount:
        return {}
    if canonical != sku:
        if evidence is not None:
            evidence["unconfirmed_panel"] = {
                "canonical_asin": canonical,
                "panel_asin": sku,
                "price": amount,
                "currency": "EUR",
            }
        return {}
    return {"price": amount, "price_currency": "EUR"}


def displayed_item_price(scope, sku, currency, prices):
    """Resolve competing offers only when the product marker and its visible price agree."""
    if scope is None or not sku or not currency or not prices or len(prices) < 2:
        return ""
    if any(not price or _amount(price) != price for price in prices):
        return ""
    products = scope.select('[data-cnstrc-product-detail="true"]', limit=2)
    if len(products) != 1 or products[0].get("data-cnstrc-item-id") != sku:
        return ""
    product = products[0]
    amount = _text(product.get("data-cnstrc-item-price"))
    if amount not in prices or Decimal(amount) <= 0:
        return ""
    blocks = product.select("[data-cnstrc-item-price]", limit=2)
    if len(blocks) != 1 or blocks[0].get("data-cnstrc-item-price") != amount:
        return ""
    values = {Decimal(price) for price in prices}
    for node in blocks[0].find_all(string=True, limit=60):
        if (
            type(node) is NavigableString
            and _offer_price(_text(str(node)), currency, values) == amount
            and _visible(node.parent)
            and owns_label(node.parent, sku)
            and not node.find_parent(class_=["line-through", "card-price", "member-price", "price-tc"])
        ):
            return amount
    return ""
