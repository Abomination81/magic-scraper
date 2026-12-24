"""Read qualified prices and listing controls from the selected offer's context."""

from __future__ import annotations

from decimal import Decimal
import json
import re
import unicodedata
from urllib.parse import parse_qsl, urljoin, urlsplit

from bs4 import NavigableString

from .offer_labels import owns_label

_DECIMAL = re.compile(r"\d{1,18}(?:\.\d{1,6})?")
_AMOUNT = re.compile(r"(\D*)(\d(?:[\d., '’]*\d)?)(\D*)")
_DISPLAY_LABEL = re.compile(r"^now\b:? *| each\.?$", re.I)
_PRICE_LABEL = re.compile(r"^(?:(?:our|current|sale|list|regular|unit) )?price\b:? *", re.I)
_OPTION_LABEL = re.compile(r"^[^\W\d_]+(?: [^\W\d_]+)+(?:,| -) (?=[$£€])")
_PRICE_NOTE = re.compile(r"\b(?:unavailable|VAT included(?:, [a-z ]+ at checkout)?)\.?$", re.I)
_NON_PRICE = re.compile(
    r"\b(?:sku|ean|upc|id|pid|mpn|ref|isbn|gtin|asin|lot|vin|qty|pcs|pack|box|set|per|buy|for|"
    r"pct|off|save|discount|shipping)\b",
    re.I,
)
_CURRENCY_MARK = re.compile(r"[A-Z]{3}|[A-Z]{1,2}\$|(?:Rp|Rs|zł|kr|Kč|Ft|тг|руб|лв)\.?|元|円")


def _text(value):
    if type(value) not in (str, int, float):
        return ""
    return " ".join(str(value).split())[:500]


def _localized_display(text: str) -> str:
    """Strip price labels at the edges, then normalize only complete localized amounts."""
    text = _DISPLAY_LABEL.sub("", text)
    if match := re.fullmatch(r"(\d{1,18})\s*€\s*(\d{2})", text):
        return f"€{match[1]}.{match[2]}"
    # A single dot can already be a decimal point, including in normalized prices.
    if match := re.fullmatch(r"(?:Rp|IDR)\s*([1-9]\d{0,2}(?:\.\d{3}){2,5})", text):
        return "IDR " + match[1].replace(".", "")
    return text


def _price_context(prefix: str, suffix: str) -> bool:
    """Keep ordinary price and option labels, but never treat SKU or OFF as currency codes."""
    suffix = re.sub(r"^[.,][–-] *", "", suffix)
    suffix = _PRICE_NOTE.sub("", suffix).strip()
    if _NON_PRICE.search(prefix) or _NON_PRICE.search(suffix):
        return False
    prefix = _OPTION_LABEL.sub("", _PRICE_LABEL.sub("", prefix))
    if prefix and suffix:
        return suffix in _SYMBOLS.get(prefix, ()) or prefix in _SYMBOLS.get(suffix, ())
    unit = prefix or suffix
    return (
        not unit
        or (len(unit) == 1 and unicodedata.category(unit) == "Sc")
        or bool(_CURRENCY_MARK.fullmatch(unit))
    )


def _amount(value: object) -> str:
    if isinstance(value, str) and len(value) > 500:
        return ""
    text = _text(value)
    if _DECIMAL.fullmatch(text):
        return text
    # A displayed minimum can also corroborate an already selected variant price.
    floor = _FROM.fullmatch(text)
    match = _AMOUNT.fullmatch(floor[1] if floor else _localized_display(text))
    if not match or not _price_context(match[1].strip(), match[3].strip()):
        return ""

    # Validate groups before joining digits so a quantity cannot become a price prefix.
    number = re.sub(r"(?<=[.,]) (?=\d{1,2}$)", "", match[2])
    if re.fullmatch(r"\d{1,3}([ '’])\d{3}(?:\1\d{3})*(?:\.\d{1,6}|,\d{1,2})?", number):
        number = re.sub(r"[ '’]", "", number)
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+,\d{1,6}", number):
        number = number.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d+,\d{1,2}", number):
        number = number.replace(",", ".")
    elif re.fullmatch(r"(?:\d{1,3}(?:,\d{3})+|\d{1,2}(?:,\d{2})+,\d{3})(?:\.\d{1,6})?", number):
        number = number.replace(",", "")
    return number if _DECIMAL.fullmatch(number) else ""


def _one(values):
    choices = {v for v in values if v}
    return choices.pop() if len(choices) == 1 else ""


def _containing_price_panel(node):
    if node.name == "product-price" and node.has_attr("selected"):
        return node
    return node.find_parent("product-price", selected=True)


def _node_text(node):
    if node is None or _containing_price_panel(node) is not None:
        return ""
    if node.find("product-price", selected=True) is not None:
        return visible_price_text(node)
    return _text(node.get("content") or node.get("href") or node.get_text(" ", strip=True))


def _displayed(node):
    while node and node.name != "[document]":
        if (
            node.has_attr("hidden")
            or node.get("aria-hidden", "").strip().casefold() == "true"
            or re.search(
                r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", node.get("style", ""), re.I
            )
        ):
            return False
        node = node.parent
    return True


_UNRELATED = re.compile(
    r"recommend|related|upsell|cross.sell|recently.viewed|shipping|delivery|carousel|similar.product", re.I
)


def _inside_offer(tag, *, purchase_aside=None):
    return _displayed(tag) and not any(
        (p.name == "aside" and p is not purchase_aside)
        or p.name in ("del", "s", "nav", "footer", "script", "template", "style", "noscript")
        or _UNRELATED.search(" ".join(p.get("class", [])) + " " + (p.get("id") or ""))
        for p in (tag, *tag.parents)
    )


def _range_end(value):
    if isinstance(value, dict):
        sales = value.get("sales")
        if not isinstance(sales, dict):
            return "", ""
        return _amount(sales.get("decimalPrice") or sales.get("value")), _text(sales.get("currency")).upper()
    return _amount(value), ""


def aggregate(offer):
    """Return an explicit aggregate, keeping both ends and a shared unit."""
    low, a = _range_end(offer.get("lowPrice", offer.get("lowprice")))
    high, b = _range_end(offer.get("highPrice", offer.get("highprice")))
    currencies = {a, b, _text(offer.get("priceCurrency")).upper()} - {""}
    if not low or not high or len(currencies) > 1 or Decimal(low) > Decimal(high):
        return {}
    if Decimal(low) != Decimal(high) and _text(offer.get("@type")).rsplit("/", 1)[-1] != "AggregateOffer":
        return {}
    result = {"price": low, "price_currency": _one(currencies)}
    if Decimal(low) != Decimal(high):
        result.update(price_basis="range_minimum", high_price=high)
    if re.fullmatch(r"[1-9]\d{0,7}", _text(offer.get("offerCount"))):
        result.update(availability="InStock", availability_basis="active_offers")
    return result


_FROM = re.compile(
    r"^\s*(?:from|starting at|alkaen|ab|à partir de|desde|vanaf|från|a partire da)\s+(\S.*)", re.I
)
_DISPLAY_AMOUNT = re.compile(r"(?:[$£€¥₹₽]|[A-Z]{3})?\s*\d[\d.,'’\s]*\s*(?:[$£€¥₹₽]|[A-Z]{3})?")
_SYMBOLS = {
    "€": {"EUR"},
    "£": {"GBP"},
    "$": {"USD", "CAD", "AUD", "ARS", "CLP", "MXN", "NZD", "SGD", "HKD"},
    "¥": {"CNY", "JPY"},
    "₹": {"INR"},
    "₽": {"RUB"},
}


def _offer_price(text, currency, prices):
    text = _localized_display(text)
    if not _DISPLAY_AMOUNT.fullmatch(text):
        return ""
    for symbol, units in _SYMBOLS.items():
        if symbol in text and currency not in units:
            return ""
    if any(code != currency for code in re.findall("[A-Z]{3}", text)):
        return ""
    amount = _amount(text)
    if not amount:
        return ""
    # A grouping separator in a display price must agree with the machine-readable amount.
    choices = {Decimal(amount)}
    if re.fullmatch(r"\D*\d{1,3}(?:\.\d{3})+\D*", text):
        digits = re.sub(r"\D", "", text)
        choices.add(Decimal(digits))
    return (
        amount
        if Decimal(amount) in prices and len(choices & prices) == 1
        else _one(format(p, "f") for p in choices & prices)
    )


def matching_offer(scope, offers, currency, *, sku=None):
    """A displayed price is required to disambiguate differing variant prices."""
    by_currency = {}
    for offer in offers:
        if amount := _amount(offer.get("price")):
            by_currency.setdefault(_text(offer.get("priceCurrency")).upper(), set()).add(Decimal(amount))
    candidates = set()
    for tag in scope.select(
        ".price-is, .current-price, .price-internet [itemprop=price], [data-sale-price]", limit=40
    ):
        text = visible_price_text(tag, sku=sku)
        for code, values in by_currency.items():
            if shown := _offer_price(text, code, values):
                candidates.add((code, shown))
    if len(candidates) == 1:
        code, amount = candidates.pop()
        result = {"price": amount, "price_currency": code, "price_basis": "displayed_offer"}
        # Membership and card promotions must not overwrite the general public price.
        specials = set()
        for tag in scope.select(".price-tc, .member-price, .card-price", limit=20):
            if not _visible_price_node(tag) or not owns_label(tag, sku, descendants=True):
                continue
            for node in tag.find_all(string=True, recursive=False):
                if type(node) is not NavigableString:
                    continue
                promo = _offer_price(_text(str(node)), code, by_currency[code])
                if promo and Decimal(promo) < Decimal(amount):
                    specials.add(promo)
        if promo := _one(specials):
            result.update(conditional_price=promo, price_basis="public_offer")
        return result
    prices = {Decimal(v) for o in offers if (v := _amount(o.get("price")))}
    if not currency or len(prices) < 2:
        return {}
    prices_shown = set()
    for tag in scope.select(".offer-price, .sale-price, [data-price-type='finalPrice']", limit=40):
        if set(tag.get("class", [])) & {"price-tc", "member-price", "card-price"}:
            continue
        if _visible_price_node(tag):
            text = visible_price_text(tag, sku=sku)
            if not text:
                continue
            amount = _offer_price(text, currency, prices)
            # Ignore nested discount badges, but never strip cents from a complete amount.
            if not amount and not _amount(text):
                amount = _one(
                    _offer_price(_text(str(t)), currency, prices)
                    for t in tag.find_all(string=True, recursive=False)
                    if type(t) is NavigableString
                )
            prices_shown.add(amount)
    if price := _one(prices_shown):
        return {"price": price, "price_basis": "displayed_offer"}
    floors = set()
    for text in scope.find_all(string=_FROM, limit=50):
        if type(text) is not NavigableString or len(text) > 90 or not _visible_price_node(text.parent):
            continue
        if owns_label(text.parent, sku) and (m := _FROM.fullmatch(_text(str(text)))):
            floors.add(_offer_price(m[1], currency, prices))
    if price := _one(floors):
        return {"price": price, "price_basis": "displayed_from"}
    return {}


def confirmed_identifier(scope, url):
    """Use an explicit SKU attribute only when it identifies the current page."""
    path = urlsplit(url).path.rstrip("/")
    found = set()
    for node in scope.select("[data-zone-data], [data-sku-id]", limit=60):
        candidate = _text(node.get("data-sku-id"))
        raw = node.get("data-zone-data", "")
        if not candidate and len(raw) < 8192 and '"skuId"' in raw:
            try:
                data = json.loads(raw)
            except (ValueError, RecursionError):
                continue
            if isinstance(data, dict):
                candidate = _text(data.get("skuId"))
        if re.fullmatch(r"[\w.-]{3,80}", candidate) and path.endswith("/" + candidate):
            found.add(candidate)
    return _one(found)


def _variant_address(address, url, key):
    if not isinstance(address, str) or not address:
        return False
    try:
        target = urlsplit(url)
        candidate = urlsplit(urljoin(url, address))
        return (
            candidate.scheme == target.scheme
            and candidate.netloc.lower() == target.netloc.lower()
            and candidate.path.rstrip("/") == target.path.rstrip("/")
            and [v for k, v in parse_qsl(candidate.query, keep_blank_values=True) if k == "variant"] == [key]
        )
    except ValueError:
        return False


_SELECTED_VARIANT = 'script[type="application/json"][data-selected-variant]'
_PRIMARY_PICKER = (
    '.product-info__variant-picker > variant-picker > script[type="application/json"][data-variant]'
)
_SECONDARY_PICKER = re.compile(r"quick[-_ ]?(?:buy|add|view)|drawer|product[-_]card", re.I)


def _picker_data(tag):
    raw = tag.string or ""
    if len(raw) <= 100_000:
        try:
            value = json.loads(raw)
        except (ValueError, RecursionError):
            return {}
        if isinstance(value, dict):
            return value
    return {}


_HIDDEN_CLASSES = {"hidden", "hide", "d-none", "is-hidden"}
_HIDDEN_LABEL_CLASSES = _HIDDEN_CLASSES | {"visually-hidden", "sr-only"}


def _hidden_by_class(node, *, accessible_label=False):
    classes = _HIDDEN_CLASSES if accessible_label else _HIDDEN_LABEL_CLASSES
    return any(classes.intersection(parent.get("class", ())) for parent in (node, *node.parents))


def _picker_conflict(scope, key, sku, *, purchase_aside=None):
    """Compare every primary picker with the requested or displayed variant."""
    picked = set()
    skus = set()
    for tag in scope.css.iselect(f"{_SELECTED_VARIANT}, {_PRIMARY_PICKER}"):
        if (
            not _displayed(tag)
            or _hidden_by_class(tag)
            or not _inside_offer(tag.parent, purchase_aside=purchase_aside)
        ):
            continue
        if any(
            _UNRELATED.search(p.name)
            or _SECONDARY_PICKER.search(" ".join((p.name, p.get("id", ""), *p.get("class", []))))
            for p in tag.parents
        ):
            continue
        data = _picker_data(tag)
        variant_id = data.get("id")
        if type(variant_id) not in (int, str) or not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}", str(variant_id)
        ):
            continue
        picked.add(str(variant_id))
        code = data.get("sku")
        if type(code) in (int, str) and 0 < len(str(code).strip()) <= 256:
            skus.add(str(code).strip())
        if len(picked) > 1 or len(skus) > 1:
            break
    sku_mismatch = len(skus) > 1 or (sku and skus and skus != {str(sku)})
    agrees = len(picked) == 1 if key is None else picked == {key}
    if not picked or (agrees and not sku_mismatch):
        return {}
    conflict = {"selected_variant_ids": sorted(picked)}
    if skus:
        conflict["selected_variant_skus"] = sorted(skus)
    return conflict


def _purchase_aside(panel):
    # Some stores place their primary purchase form in a complementary landmark.
    box = panel.find_parent(id="buy_box")
    return box.find_parent("aside", class_="purchase") if box else None


def _price_panel(scope):
    panels = scope.find_all("product-price", selected=True, limit=2)
    if len(panels) != 1 or not re.fullmatch(r"[0-9]{1,32}", panels[0]["selected"]):
        return None, None
    panel = panels[0]
    aside = _purchase_aside(panel)
    if not _inside_offer(panel, purchase_aside=aside) or _hidden_by_class(panel):
        return None, None
    return panel, aside


def _record_picker_conflict(scope, url, product, evidence):
    """Preserve conflicts even when selection fell back to unbound product fields."""
    requested = {v for k, v in parse_qsl(urlsplit(url).query, keep_blank_values=True) if k == "variant"}
    panel, aside = _price_panel(scope)
    if len(requested) == 1 and "" not in requested:
        key = next(iter(requested))
    elif not requested:
        # An explicitly selected SKU can disagree even when neither URL nor price has an ID.
        key = panel["selected"] if panel is not None else None
    else:
        return
    conflict = _picker_conflict(scope, key, product.get("sku"), purchase_aside=aside)
    if conflict:
        evidence.update(conflict)
        # Without a query the review cannot compare picker IDs against the request.
        if not requested and "sku" not in evidence.get("conflicts", ()):
            evidence.setdefault("conflicts", []).append("sku")


def _visible_price_node(node, *, panel=None, purchase_aside=None, accessible_label=False):
    # Only the variant binding path can claim text belonging to a selected panel.
    return (
        _inside_offer(node, purchase_aside=purchase_aside)
        and not _hidden_by_class(node, accessible_label=accessible_label)
        and _containing_price_panel(node) is panel
    )


def _price_fragments(node, panel):
    aside = _purchase_aside(panel) if panel is not None else None
    fragments = []
    for text in node.strings:
        value = text.strip()
        if not value or not _visible_price_node(text.parent, panel=panel, purchase_aside=aside):
            continue
        sup = text.find_parent("sup")
        if sup is not None and fragments and fragments[-1][0] is sup:
            fragments[-1] = (sup, fragments[-1][1] + value)
        else:
            fragments.append((sup, value))
    return fragments


def visible_price_text(node, *, sku=None, panel=None):
    """Read visible price fragments owned by this offer, including raised cents."""
    variant = panel["selected"] if panel is not None else None
    if not owns_label(node, sku, variant=variant, descendants=True):
        return ""
    parts = []
    for sup, value in _price_fragments(node, panel):
        if sup is not None and value.isdecimal() and parts and parts[-1][-1].isdecimal():
            # A footnote following a decimal amount is not another digit.
            if len(value) == 2 and re.fullmatch(r"\D*\d+", parts[-1]):
                parts[-1] += "." + value
            continue
        parts.append(value)
    return _text(" ".join(parts))


def _matches_visible_price(node, expected, currency, *, sku, panel=None):
    text = visible_price_text(node, sku=sku, panel=panel)
    if currency not in text and not any(
        mark in text and currency in units for mark, units in _SYMBOLS.items()
    ):
        return False
    return bool(_offer_price(text, currency, {expected}))


def active_price_variant(scope, url, sku, offers):
    """Bind the selected price element to one SKU, variant URL and displayed offer."""
    if not scope or not url or not sku:
        return None
    panel, aside = _price_panel(scope)
    if panel is None:
        return None
    key = panel["selected"]
    selection = parse_qsl(urlsplit(url).query, keep_blank_values=True)
    if selection and selection != [("variant", key)]:
        return None
    if _picker_conflict(scope, key, sku, purchase_aside=aside):
        return None
    choices = [o for o in offers if _variant_address(o.get("url"), url, key)]
    if len(choices) != 1 or _text(choices[0].get("sku")) != sku:
        return None
    offer = choices[0]
    if sum(_text(o.get("sku")) == sku for o in offers) != 1:
        return None
    if parse_qsl(urlsplit(offer["url"]).query, keep_blank_values=True) != [("variant", key)]:
        return None
    variants = panel.find_all("product-variant", id=key, recursive=False, limit=2)
    labels = panel.find_all("div", recursive=False, limit=2)
    if len(variants) != 1 or len(labels) != 1 or not _inside_offer(labels[0], purchase_aside=aside):
        return None
    if not owns_label(variants[0], sku, variant=key):
        return None
    currency = _text(offer.get("priceCurrency")).upper()
    amount = _amount(offer.get("price"))
    stated = variants[0].get("price", "")
    if not amount or not _DECIMAL.fullmatch(stated) or not re.fullmatch("[A-Z]{3}", currency):
        return None
    if not _matches_visible_price(labels[0], Decimal(amount), currency, sku=sku, panel=panel):
        return None
    return offer, {"id": key, "displayed": amount, "attribute": stated, "currency": currency}


def variant_by_offer(scope, url: str, variants: list[dict]):
    """Match one uniquely addressed sibling offer in the absence of a cart selection."""
    target = urlsplit(url)
    query = parse_qsl(target.query, keep_blank_values=True)
    if len(query) != 1 or query[0][0] != "variant" or not query[0][1] or target.fragment:
        return None
    if scope.select_one(f"{_SELECTED_VARIANT}, {_PRIMARY_PICKER}"):
        return None
    choices = {}
    skus = set()
    for item in variants:
        offer = _single_offer(item)
        sku = _text(item.get("sku"))
        if not sku or sku in skus or _text(offer.get("sku", sku)) != sku:
            return None
        address = offer.get("url")
        if not isinstance(address, str) or not address or len(address) > 4096:
            return None
        try:
            dest = urlsplit(urljoin(url, address))
        except ValueError:
            return None
        params = parse_qsl(dest.query, keep_blank_values=True)
        if len(params) != 1 or params[0][0] != "variant" or not params[0][1] or dest.fragment:
            return None
        key = params[0][1]
        if key in choices or not _variant_address(address, url, key):
            return None
        if item.get("url") and not _variant_address(item["url"], url, key):
            return None
        if item.get("@id") and not _variant_address(item["@id"], url, key):
            return None
        choices[key] = item
        skus.add(sku)
    return choices.get(query[0][1])


def selected_variant(scope, url, variants):
    """Cross-check the selected cart id and SKU against the product group."""
    ids = {v for k, v in parse_qsl(urlsplit(url).query[:8000]) if k == "variant"}
    matched = set()
    for tag in scope.select(_SELECTED_VARIANT, limit=10):
        value = _picker_data(tag)
        key, sku = _text(value.get("id")), _text(value.get("sku"))
        if not key or not sku or (ids and ids != {key}):
            continue
        for i, item in enumerate(variants):
            if _text(item.get("sku")) == sku and _text(item.get("@id")).rsplit("/", 1)[-1] == key:
                matched.add(i)
    # A picker can appear again in a quick-buy drawer. Only a primary picker
    # with a matching SKU and same-product variant URL identifies an offer.
    pickers = scope.select(_PRIMARY_PICKER, limit=3)
    if len(pickers) >= 3:
        return None
    for tag in pickers:
        if not _inside_offer(tag.parent):
            continue
        value = _picker_data(tag)
        key, sku = _text(value.get("id")), _text(value.get("sku"))
        if not key or not sku or (ids and ids != {key}):
            return None
        choices = []
        for i, item in enumerate(variants):
            if _text(item.get("sku")) != sku:
                continue
            offer = _single_offer(item)
            if _variant_address(item.get("@id"), url, key) and _variant_address(offer.get("url"), url, key):
                choices.append(i)
        if len(choices) != 1:
            return None
        matched.add(choices[0])
    return variants[matched.pop()] if len(matched) == 1 else None


def _single_offer(item):
    offer = item.get("offers")
    if isinstance(offer, list) and len(offer) == 1:
        offer = offer[0]
    return offer if isinstance(offer, dict) else {}


def _variant_minimum(group, url, product):
    """Identify the child offering the displayed minimum without selecting it."""
    address = _text(group.get("url"))
    try:
        if not address or urljoin(url, address).split("#")[0] != url.split("#")[0]:
            return {}
    except ValueError:
        return {}
    parent = _text(group.get("productGroupID"))
    variants = group.get("hasVariant")
    if not isinstance(variants, list) or len(variants) < 2:
        return {}
    if parent and product.get("sku") and product["sku"] != parent:
        return {}
    low = Decimal(product["price"])
    matches = []
    for variant in variants:
        if not isinstance(variant, dict):
            return {}
        offer = _single_offer(variant)
        if _text(offer.get("priceCurrency")).upper() != product["price_currency"]:
            return {}
        price = _amount(offer.get("price"))
        if not price or Decimal(price) < low:
            return {}
        if Decimal(price) == low:
            matches.append((variant, offer))
    if not matches:
        return {}
    facts = {"scope": "variants"}
    if parent:
        facts["product_group_id"] = parent
    if len(matches) == 1:
        variant, offer = matches[0]
        sku = _text(variant.get("sku"))
        if (
            sku
            and sku != parent
            and _text(offer.get("sku", sku)) == sku
            and sum(_text(v.get("sku")) == sku for v in variants) == 1
        ):
            facts["variant_sku"] = sku
    return facts


_SHOP_IDS = ("data-shopid", "data-shop-id", "data-merchant-id", "data-seller-id")
_SHOP_ROWS = ", ".join(f"[{key}]" for key in _SHOP_IDS)


def _row_text(row, selector, sku):
    nodes = row.select(selector, limit=2)
    if len(nodes) != 1 or not owns_label(nodes[0], sku, descendants=True):
        return ""
    value = nodes[0].string
    return _text(str(value)) if type(value) is NavigableString and _inside_offer(value.parent) else ""


def _merchant_row(row, sku, currency):
    shops = {row[key] for key in _SHOP_IDS if row.has_attr(key)}
    products = {row[key] for key in ("data-productid", "data-product-id") if row.has_attr(key)}
    # Some rows carry the product and shop identifiers only on a local action control.
    controls = row.select("[data-ajaxurl], [data-ajax-url]", limit=5)
    if len(controls) > 4:
        return None
    for control in controls:
        if not _inside_offer(control):
            continue
        target = control.get("data-ajaxurl") or control.get("data-ajax-url", "")
        if len(target) > 4096:
            return None
        try:
            params = parse_qsl(urlsplit(target).query, keep_blank_values=True, max_num_fields=40)
        except ValueError:
            return None
        for key, value in params:
            if key.casefold() == "productid":
                products.add(value)
            elif key.casefold() == "shopid":
                shops.add(value)
    if products != {sku} or len(shops) != 1:
        return None
    shop = shops.pop()
    if not re.fullmatch(r"[\w.-]{1,80}", shop):
        return None
    seller = _row_text(row, '[itemprop="seller"], [class$="__name"], .merchant-name, .seller-name', sku)
    name = seller.rstrip(":").strip()
    text = _row_text(row, '[itemprop="price"], [class$="__price"], .price', sku)
    text = re.sub(r"б\.\s*р\.$", "BYN", text, flags=re.I)
    amount = _amount(text)
    if not name or not amount or not (currency in text or any(symbol in text for symbol in _SYMBOLS)):
        return None
    if not _offer_price(text, currency, {Decimal(amount)}):
        return None
    return Decimal(amount), shop, name


def _merchant_minimum(scope, item, product):
    offer = _single_offer(item)
    sku = product.get("sku")
    if not sku or not product.get("high_price"):
        return {}
    bounds = aggregate(offer)
    if any(bounds.get(k) != product[k] for k in ("price", "high_price", "price_currency")):
        return {}
    count = _text(offer.get("offerCount"))
    if not re.fullmatch(r"[1-9]\d?", count):
        return {}
    rows = [row for row in scope.select(_SHOP_ROWS, limit=100) if _inside_offer(row)]
    if len(rows) != int(count) or any(row.parent is not rows[0].parent for row in rows):
        return {}
    offers = {}
    for row in rows:
        match = _merchant_row(row, sku, product["price_currency"])
        if not match:
            return {}
        amount, shop, name = match
        if shop in offers:
            return {}
        offers[shop] = (amount, name)
    low, high = Decimal(product["price"]), Decimal(product["high_price"])
    amounts = [price for price, _ in offers.values()]
    if (min(amounts), max(amounts)) != (low, high):
        return {}
    facts = {"scope": "merchants"}
    cheapest = [(shop, name) for shop, (price, name) in offers.items() if price == low]
    if len(cheapest) == 1:
        facts.update(merchant_id=cheapest[0][0], merchant=cheapest[0][1])
    return facts


def associate_minimum(scope, url, items, product, evidence):
    """Record picker conflicts independently of any minimum offer and its owner."""
    _record_picker_conflict(scope, url, product, evidence)
    basis = evidence.get("basis", {}).get("price")
    if basis not in ("displayed_from", "range_minimum") or evidence.get("price") != "json_ld":
        return
    if not product.get("price_currency") or {"sku", "price_currency"}.intersection(
        evidence.get("conflicts", [])
    ):
        return
    products = [
        (kind, item)
        for item in items
        if isinstance(item, dict)
        and (kind := _text(item.get("@type")).rsplit("/", 1)[-1]) in ("ProductGroup", "Product")
    ]
    if len(products) != 1:
        return
    kind, item = products[0]
    if basis == "displayed_from" and kind == "ProductGroup":
        facts = _variant_minimum(item, url, product)
        if facts.get("product_group_id") and facts["product_group_id"] == product.get("sku"):
            evidence["basis"].setdefault("sku", "product_group_id")
    elif basis == "range_minimum" and kind == "Product":
        facts = _merchant_minimum(scope, item, product)
        # The visible-text pass may have already counted this exact row.
        observed = evidence.get("observations", {}).get("price", {})
        if facts and "visible_text" not in observed and "visible" not in observed:
            observed["merchant_row"] = product["price"]
    else:
        return
    if facts:
        evidence["minimum_offer"] = dict(
            facts, price=product["price"], price_currency=product["price_currency"]
        )


def inventory_status(document, product):
    """Resolve a stale generic backorder flag only with two matching, item-scoped records."""
    if not product.get("sku") or not product.get("price"):
        return {}
    active = set()
    stocked = set()
    for script in document.find_all("script", src=False, limit=160):
        raw = script.string or ""
        if not raw or len(raw) > 150_000:
            continue
        try:
            if script.get("type") == "text/x-magento-init" and '"is_salable"' in raw:
                items = json.loads(raw)["*"]["Magento_Catalog/js/product/view/provider"]["data"]["items"]
                if isinstance(items, dict):
                    for k, item in items.items():
                        if (
                            isinstance(item, dict)
                            and k
                            and _text(item.get("id")) == k
                            and item.get("is_available") is True
                            and item.get("is_salable") in ("1", 1)
                        ):
                            active.add(k)
            elif '"productId"' in raw and (
                match := re.search(r"\b(?:var|let|const)\s+product\s*=\s*(?=\{)", raw)
            ):
                data, _ = json.JSONDecoder().raw_decode(raw, match.end())
                if not isinstance(data, dict) or _text(data.get("sku")) != product["sku"]:
                    continue
                price = _amount(data.get("price"))
                if (
                    price
                    and Decimal(price) == Decimal(product["price"])
                    and data.get("currency") == product.get("price_currency")
                    and type(data.get("stock")) in (int, float)
                    and data["stock"] > 0
                    and _text(data.get("status")).casefold() == "in stock"
                ):
                    stocked.add(_text(data.get("productId")))
        except (KeyError, TypeError, ValueError, RecursionError):
            continue
    if len(active & stocked) == 1:
        return {"availability": "InStock", "availability_basis": "stock_and_sale_status"}
    return {}


def _linked_listing(scope, url, sku):
    prices = set()
    for link in scope.select('a[href*="/offer-listing/"]', limit=60):
        if not _inside_offer(link):
            continue
        try:
            p = urlsplit(urljoin(url, link.get("href", "")))
            if p.hostname != urlsplit(url).hostname or not re.search(
                r"/offer-listing/" + re.escape(sku) + r"(?:/|$)", p.path
            ):
                continue
        except ValueError:
            continue
        tags = link.select(".a-color-price,.price,[itemprop=price]", limit=4)
        prices.update(_amount(_node_text(tag)) for tag in tags if owns_label(tag, sku, descendants=True))
        if not tags and owns_label(link, sku, descendants=True):
            for token in link.stripped_strings:
                if _DISPLAY_AMOUNT.fullmatch(token) and (re.search(r"[$£€¥₹₽]|[A-Z]{3}", token)):
                    prices.add(_amount(token))
    return _one(prices)


def _current_bid(scope, sku):
    amounts = set()
    for box in scope.select('[class*="biddingbox" i], [data-auction], .bid-panel', limit=10):
        if not _inside_offer(box):
            continue
        for status in box.select('[class*="status" i], .current-bid', limit=10):
            if not _inside_offer(status) or not owns_label(status, sku, descendants=True):
                continue
            text = _text(status.get_text(" ", strip=True))
            match = re.fullmatch(r"(.+?)\s+[1-9][\d,]*\s+bids?", text, re.I)
            if match and _DISPLAY_AMOUNT.fullmatch(match[1]):
                amounts.add(_amount(match[1]))
    return _one(amounts)


def listing_details(scope, url, visible, ld, document, *, index=None):
    """Context for a purchase, bid, or enquiry. No controls are activated."""
    search = index if index is not None else scope
    extra = {}
    sku = visible.get("sku") or ld.get("sku")
    unit_prices = set()
    for tier in search.select(".pricebook.active .range, [data-price-book-id] .range", limit=50):
        if not _inside_offer(tier) or not re.fullmatch(r"1\s*[-–]\s*[1-9]\d*", _node_text(tier)):
            continue
        unit_price = tier.parent.select_one(".price")
        if unit_price and _inside_offer(unit_price) and owns_label(unit_price, sku, descendants=True):
            unit_prices.add(_amount(_node_text(unit_price)))
    if unit := _one(unit_prices):
        extra.update(price=unit, price_basis="single_unit_tier")
    if sku and not visible.get("price") and not ld.get("price"):
        if linked := _linked_listing(scope, url, sku):
            extra.update(
                price=linked,
                price_basis="linked_offer",
                availability="InStock",
                availability_basis="linked_offer",
            )
    if ld.get("price") and (bid := _current_bid(scope, sku)):
        extra.update(price=bid, price_basis="current_bid", starting_price=ld["price"])
    if not (ld.get("price") or visible.get("price") or extra.get("price")) and sku:
        amounts = {
            _amount(_node_text(n))
            for n in search.select(".notax .price, .price-excluding-tax .price", limit=20)
            if _inside_offer(n) and owns_label(n, sku, descendants=True)
        }
        if net := _one(amounts):
            extra.update(price=net, price_basis="excluding_tax")
    for tag in search.select(
        ".availability-box__item, .product_page_price, .product-availability, .stock-status, .product-info li",
        limit=80,
    ):
        if not _inside_offer(tag):
            continue
        text = _text(tag.get_text(" ", strip=True)).casefold()
        if re.search(
            r"nie je možné produkt kúpiť|אינו במלאי|razpoložljivost:\s*ni na zalogi|not available (?:to buy|for purchase) online",
            text,
        ):
            extra.update(availability="OutOfStock", availability_basis="explicit_unavailable")
            break
        if re.fullmatch(r"razpoložljivost:\s*(?:dobavljivo|na zalogi)", text):
            extra.update(availability="InStock", availability_basis="displayed_stock")
    if not (ld.get("availability") or visible.get("availability") or extra.get("availability")) and sku:
        controls = search.select("button.reply-button[data-href]", limit=15)
        identifier = scope.select_one("#detail-adno")
        if identifier and _node_text(identifier) == sku:
            # Some classified ads put the seller's panel in a sibling sidebar.
            controls.extend(document.select('button[data-contact-btn="true"]', limit=15))
        for tag in controls:
            if not _displayed(tag) or tag.has_attr("disabled") or tag.get("aria-disabled") == "true":
                continue
            if sku in tag.get("data-href", "").split("/") or (
                tag.get("data-contact-btn") == "true" and identifier is not None
            ):
                extra.update(availability="InStock", availability_basis="active_listing")
                break
    return extra
