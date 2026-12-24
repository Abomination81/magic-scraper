"""Reconcile stock, ordering options and delivery restrictions for the same product."""

from __future__ import annotations

import re

from .offer_labels import owns_label
from .product_offers import _inside_offer, _text


_SOLD_OUT = re.compile(r"sold out|out of stock|搶購一空|已售完|已售罄|已完售", re.I)
_PANEL = ".product-purchase, .product-buy-widget, .buy-box, .buybox"
_HIDDEN = {"hidden", "hide", "d-none", "is-hidden", "visually-hidden"}
_STATUS = "#availability, #product-availability, .product-availability, .stock-status, .product-info li"
_CART = 'button, input[type="submit"], [role="button"]'
_SPECIAL_ORDER = re.compile(r"sur commande|special order(?: only)?", re.I)
_ITEM_LABEL = re.compile(r"\b(?:sku|(?:item|part)\s*(?:#|no\.?|number))$", re.I)
_LEAD_TIME = re.compile(
    r"rok dobave:\s*\d+(?:\s*[-‐‑‒–—−]\s*\d+)?\s+(?:delovn\w* )?(?:dan|dni|dneva|ted\w+)", re.I
)
_DESTINATION = re.compile(
    r"\bkann nicht an (?:den|die) (?:von (?:dir|ihnen) )?(?:aus)?gewählten? "
    r"(?:zustellungsort|lieferort|lieferadresse|adresse) (?:versendet|verschickt|geliefert) werden\b"
    r"|\bthis (?:item|product) (?:cannot|can't) be (?:shipped|delivered) to "
    r"(?:your|the) selected (?:delivery )?(?:address|location|destination)\b",
    re.I,
)


def _visible(node):
    return _inside_offer(node) and not any(
        _HIDDEN.intersection(parent.get("class", [])) for parent in (node, *node.parents)
    )


def _visible_text(node):
    return " ".join(text.strip() for text in node.strings if text.strip() and _visible(text.parent))


def _matches_item(node, sku, require_id):
    parents = (node, *node.parents)
    if not _visible(node) or any(parent.has_attr("data-variant-id") for parent in parents):
        return False
    # A selected variant can differ from the request. In that case the notice
    # needs its own matching identifier, even when the page selection is known.
    markers = {
        value
        for tag in (*parents, *node.select("[data-sku], [data-asin]", limit=10))
        for key, value in tag.attrs.items()
        if key.startswith("data-") and key.endswith(("-sku", "-asin")) and value
    }
    return markers == {sku} if markers else not require_id


def _special_order_table(scope, sku):
    """Only accept a status paired with one matching item number in the same table."""
    for text in scope.find_all(string=_SPECIAL_ORDER, limit=8):
        table = text.find_parent("table")
        if not table or not _matches_item(table, sku, False) or table.select_one("table, [data-variant-id]"):
            continue
        rows = table.find_all("tr", limit=25)
        if len(rows) == 25:
            continue
        codes, statuses = set(), set()
        for row in rows:
            label, _, value = _visible_text(row).partition(":")
            if _ITEM_LABEL.search(label.strip()):
                codes.add(_text(value))
            elif label.strip().casefold() == "status":
                statuses.add(_text(value).casefold())
        if codes == {sku} and len(statuses) == 1 and _SPECIAL_ORDER.fullmatch(statuses.pop()):
            return True
    return False


def _order_terms(scope, sku, require_id):
    terms = {}
    for node in scope.select(_STATUS, limit=40):
        if not _matches_item(node, sku, require_id):
            continue
        text = _text(_visible_text(node))
        if _DESTINATION.search(text):
            terms["delivery_restriction"] = "selected_destination"
        heading = node.find(["strong", "b"])
        label = _text(_visible_text(heading)) if heading else text
        if _SPECIAL_ORDER.fullmatch(label) and text.startswith(label):
            terms["order_option"] = "special_order"
        # A stated lead time qualifies "obtainable" only within the same offer's list.
        if node.name == "li" and re.fullmatch(r"razpoložljivost:\s*dobavljivo", text, re.I):
            if any(
                _matches_item(line, sku, require_id) and _LEAD_TIME.fullmatch(_text(_visible_text(line)))
                for line in node.parent.find_all("li", recursive=False, limit=20)
            ):
                terms["order_option"] = "orderable"
    if "order_option" not in terms and not require_id and _special_order_table(scope, sku):
        terms["order_option"] = "special_order"
    return terms


def _has_stock_label(scope):
    if scope.get("data-availability") or scope.get("data-stock-status"):
        return True
    for node in scope.select(
        _STATUS + ", [data-availability], [data-stock-status], .stock, .pricing .availability", limit=40
    ):
        if not _visible(node):
            continue
        if node.get("data-availability") or node.get("data-stock-status"):
            return True
        if re.search(
            r"\b(?:in stock|en stock|auf lager|na zalogi|disponibil\w*|available)\b",
            _visible_text(node),
            re.I,
        ):
            return True
    return False


def _has_cart(scope):
    for control in scope.select(_CART, limit=100):
        if not _visible(control) or control.has_attr("disabled") or control.get("aria-disabled") == "true":
            continue
        if "add-to-cart" in control.get("class", []) or re.fullmatch(
            r"add to (?:cart|basket|bag)|buy now", _visible_text(control), re.I
        ):
            return True
    return False


def _separate_order_terms(scope, result, evidence, observations):
    if result.get("order_option") == "configurable":
        observations.setdefault("order_option", {"visible": "configurable"})
    sku = result.get("sku")
    conflict = "sku" in evidence.get("conflicts", ())
    if (
        not sku
        or conflict
        and (evidence.get("selected_asin") != sku or evidence.get("requested_asin") == sku)
    ):
        return
    terms = _order_terms(scope, sku, require_id=conflict)
    if not terms:
        return
    for field, value in terms.items():
        if field not in result:
            result[field] = value
            evidence[field] = "visible"
            observations[field] = {"visible": value}

    stock = observations.get("availability", {})
    basis = result.get("availability_basis")
    if stock.get("visible") != "InStock" or basis not in (None, "purchase_control", "displayed_stock"):
        return
    if basis == "displayed_stock" and terms.get("order_option") != "orderable":
        return
    # The merge drops the control basis when structured stock exists. Keep an
    # independent stock label, including a genuine disagreement with that source.
    if basis is None and not _has_cart(scope):
        return
    if basis != "purchase_control" and _has_stock_label(scope):
        return
    del stock["visible"]
    if not stock:
        observations.pop("availability")
    if evidence.get("availability") == "visible":
        for key in ("availability", "availability_basis"):
            result.pop(key, None)
            evidence.pop(key, None)
        if stock:
            evidence["availability"], result["availability"] = next(iter(stock.items()))
    conflicts = evidence.get("conflicts", [])
    if "availability" in conflicts and len(set(stock.values())) <= 1:
        conflicts.remove("availability")
        if not conflicts:
            evidence.pop("conflicts")


def _variant_container(node):
    return any(
        re.search(r"(?:^|[-_])(?:variant|option|swatch)(?:$|[-_])", cls, re.I)
        for parent in (node, *node.parents, *node.find_all(class_=True))
        for cls in parent.get("class", ())
    )


def _sold_out_panel(scope, name, sku):
    panels = [node for node in scope.select(_PANEL) if _visible(node)]
    if len(panels) != 1:
        return False
    panel = panels[0]
    headings = panel.find_all(["h1", "h2", "h3"], recursive=False, limit=2)
    if len(headings) != 1 or _visible_text(headings[0]) != name:
        return False
    if not owns_label(panel, sku, descendants=True) or _variant_container(panel):
        return False
    # A disabled option beside an enabled one says nothing about the whole product.
    if panel.select_one('select, input[type="radio"]'):
        return False
    controls = [
        node
        for node in panel.select('button, [role="button"], input[type="submit"], a[href]')
        if _visible(node)
    ]
    if len(controls) != 1:
        return False
    button = controls[0]
    if not _matches_item(button, sku, False):
        return False
    disabled = (
        button.has_attr("disabled")
        or button.get("aria-disabled") == "true"
        or "disabled" in button.get("class", [])
    )
    return disabled and bool(_SOLD_OUT.fullmatch(_visible_text(button)))


def _named_sellout(scope, name, sku):
    notices = [
        node
        for node in scope.select(":is(.soldout,.sold-out,.sold_out) > :is(h2,h3,[role=heading])")
        if _visible(node) and not _variant_container(node)
    ]
    if len(notices) != 1 or not owns_label(notices[0], sku, descendants=True):
        return False
    title = re.escape(name)
    # Require the exact title and an unconditional sellout of the entire item.
    return bool(
        re.fullmatch(
            rf"(?:{title}\s+(?:(?:is |has )?sold out|is out of stock)|【{title}】(?:感謝[^。！？,，]{{1,25}}[，,])?已全數賣光光)[.!。！]?",
            _visible_text(notices[0]),
            re.I,
        )
    )


def reconcile_offer_status(scope, result, evidence, observations):
    """Prefer a matching sold-out control while keeping the contradictory observation."""
    _separate_order_terms(scope, result, evidence, observations)
    sku = result.get("sku")
    name = result.get("name")
    identifiers = observations.get("sku", {})
    if (
        result.get("availability") != "InStock"
        or evidence.get("availability") != "json_ld"
        or evidence.get("name") != "json_ld"
        or evidence.get("conflicts")
        or not sku
        or not name
        or identifiers.get("json_ld") != sku
        or identifiers.get("visible", identifiers.get("page_url")) != sku
        or observations.get("availability") != {"json_ld": "InStock"}
    ):
        return
    if not _sold_out_panel(scope, name, sku):
        return
    titles = {_visible_text(node) for node in scope.find_all("h1") if _visible(node)}
    if titles != {name}:
        return
    result.update(availability="OutOfStock", availability_basis="explicit_unavailable")
    evidence["availability"] = "visible"
    observations["availability"]["visible"] = "OutOfStock"
    if evidence.get("unselected_offers") or not _named_sellout(scope, name, sku):
        evidence.setdefault("conflicts", []).append("availability")
        return
    # Preserve obsolete structured values for audit, outside the current sale.
    observations["superseded_availability"] = {"json_ld": observations["availability"].pop("json_ld")}
    observations["availability"]["sold_out_heading"] = "OutOfStock"
    evidence["resolved_conflicts"] = {"availability": "disabled_control_and_named_sellout"}
    if result.get("price"):
        evidence["price_excluded"] = "sold_out"
        for key in ("price", "price_currency"):
            result.pop(key, None)
            evidence.pop(key, None)
            if key in observations:
                observations["superseded_" + key] = observations.pop(key)
