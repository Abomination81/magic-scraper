"""Fill gaps only when the product controls and the selected offer agree."""

from __future__ import annotations

from copy import copy
import json
import re
from urllib.parse import urljoin, urlsplit

from bs4 import NavigableString

from .offer_status import _visible, _visible_text
from .product_offers import _displayed, _inside_offer, _node_text, _text


_PRODUCT_NUMBER = re.compile(r"[-/]([0-9]{5,18})(?:\.html?)?/?$")
_PRODUCT_LABEL = re.compile(
    r"^\s*(?:(?P<code>kód(?: produktu)?|product code)|produktové číslo|product number)\s*[:：]\s*", re.I
)
_ASIN_PATH = re.compile(r"/(?:dp|gp/product)/([A-Z0-9]{10})(?:/|$)")
_ASIN_TITLE = "#title_feature_div[data-csa-c-asin]"
_ASIN_CART = '#buybox form#addToCart input:is([name="ASIN" i], [name="items[0.base][asin]" i])'
_UNAVAILABLE = re.compile(r"^\s*producto\s+no\s+disponible[.!]?\s*$", re.I)
_SKU = re.compile(r"^\s*sku\b", re.I)
_OTHER_ITEMS = re.compile(
    r"recommend|related|upsell|cross.sell|recently.viewed|carousel|similar.product", re.I
)
_CART_ID = 'form[action*="/cart/add"] input[name="id"][value]'
_OFFER_MARKERS = (
    ':is(section, article, div, form):is([data-sku], [data-variant-id]), form[action*="/cart/add"]'
)


def _cart_card(form, boundary):
    """Price and stock can sit outside the form, inside the same product card."""
    card = form
    for parent in form.parents:
        if parent is boundary:
            break
        if parent.name in ("section", "article"):
            card = parent
            break
        if parent.name == "div":
            card = parent
    return card


def _other_item(panel, sku, variant):
    other_sku = _text(panel.get("data-sku"))
    if other_sku and other_sku.casefold() != sku.casefold():
        return True
    other_variant = _text(panel.get("data-variant-id"))
    if other_variant and other_variant != variant:
        return True
    if panel.name != "form" or "/cart/add" not in panel.get("action", ""):
        return False
    ids = panel.select('input[name="id"][value]', limit=2)
    if len(ids) != 1:
        return False
    cart_id = _text(ids[0]["value"])
    return bool(cart_id and cart_id != variant)


def _foreign_offers(primary, sku, variant):
    """Keep independent controls in the same wrapper, even when there are several carts."""
    foreign = []
    retained = set()
    for panel in primary.parent.select(_OFFER_MARKERS):
        if panel is primary or any(parent is primary for parent in panel.parents):
            continue
        if _other_item(panel, sku, variant):
            foreign.append(panel)
        else:
            retained.add(id(panel))
            retained.update(map(id, panel.parents))
    # Multiple markers can identify one accessory. Only a retained item makes its card shared.
    for panel in foreign:
        card = _cart_card(panel, primary.parent) if panel.name == "form" else panel
        yield panel if id(card) in retained else card


def _remove_foreign_offers(document, panels):
    """An explicit form owner takes precedence over the enclosing product card."""
    omitted = {id(panel): panel for panel in panels}

    def outer_card(node):
        return next((p for p in reversed(list(node.parents)) if id(p) in omitted), None)

    controls = document.select("button[form], input[form]")
    if controls:
        owners = {}
        for form in document.select("form[id]"):
            owners.setdefault(form["id"], id(form) in omitted or outer_card(form) is not None)
        for control in controls:
            foreign = owners.get(control["form"])
            if foreign:
                control.decompose()
            elif foreign is False and (card := outer_card(control)) is not None:
                if _visible(control) and offer_control(control):
                    card.insert_before(control.extract())
    for panel in reversed(list(omitted.values())):
        if panel.parent is not None:
            panel.decompose()


def offer_document(soup, scope, product):
    """Exclude separately identified sibling offers before collecting any of their fields."""
    sku = product.get("sku")
    if not sku or not product.get("name"):
        return soup
    headings = scope.find_all("h1", limit=2)
    if len(headings) != 1 or _text(_visible_text(headings[0])) != product["name"]:
        return soup
    primary = headings[0].find_parent(["section", "article"])
    if primary is None or not any(parent is scope for parent in primary.parents):
        return soup
    inputs = primary.select(_CART_ID, limit=2)
    if len(inputs) != 1 or not (variant := _text(inputs[0]["value"])):
        return soup
    if primary.has_attr("data-sku") and _text(primary["data-sku"]).casefold() != sku.casefold():
        return soup

    if next(_foreign_offers(primary, sku, variant), None) is None:
        return soup

    # Keep ancestor visibility and document metadata intact without changing the shared DOM.
    selected = copy(soup)
    main = selected.find("main") or selected
    primary = main.find("h1").find_parent(["section", "article"])
    _remove_foreign_offers(selected, _foreign_offers(primary, sku, variant))
    return selected


def _unbound_accessory_control(node):
    """An empty accessory picker in a sibling section can have its own active cart button."""
    overlay = node.find_parent(class_="product-modal-overlay")
    if overlay is None or node.get("form") or node.find_parent("form"):
        return False
    if (
        overlay.has_attr("data-sku")
        or overlay.has_attr("data-variant-id")
        or overlay.select_one('[data-variant-id], [data-sku], [name="id"]')
    ):
        return False
    section = overlay.find_parent(class_="shopify-section")
    main = section.find_parent("main") if section else None
    headings = main.find_all("h1", limit=2) if main else []
    if len(headings) != 1:
        return False
    primary = headings[0].find_parent(class_="shopify-section")
    if primary is None or primary is section or primary.parent is not section.parent:
        return False
    return primary.select_one('form[action*="/cart/add"] input[name="id"]') is not None


def offer_control(node):
    """Exclude navigation shortcuts and other items without rejecting page-wide shipping classes."""
    if not _displayed(node) or _unbound_accessory_control(node):
        return False
    return not any(
        parent.name in ("nav", "footer", "template", "noscript")
        or parent.get("role") == "navigation"
        or _OTHER_ITEMS.search(" ".join(parent.get("class", [])) + " " + (parent.get("id") or ""))
        for parent in node.parents
    )


def selected_asin(scope, url, landing):
    """A landing page may select a different variant. Require three matching item markers."""
    document = scope.find_parent("html") or scope
    links = document.select('head > link[rel~="canonical" i]', limit=2)
    if len(links) != 1:
        return None
    try:
        source = urlsplit(url)
        target = urlsplit(urljoin(url, links[0].get("href", "")))
    except ValueError:
        return None
    if (target.scheme, target.netloc) != (source.scheme, source.netloc):
        return None
    match = _ASIN_PATH.search(target.path)
    if not match or match.end() != len(target.path) or match[1] == landing:
        return None
    code = match[1]
    fields = scope.select(_ASIN_CART, limit=4)
    primary = [n for n in fields if n["name"].casefold() == "asin"]
    titles = scope.select(_ASIN_TITLE, limit=2)
    if len(fields) == 4 or len(primary) != 1 or len(titles) != 1:
        return None
    headings = titles[0].select("h1 #productTitle", limit=2)
    if (
        titles[0]["data-csa-c-asin"] == code
        and primary[0].get("type", "").casefold() == "hidden"
        and _inside_offer(primary[0])
        and all(field.get("value") == code for field in fields)
        and len(headings) == 1
        and _visible_text(headings[0])
    ):
        return code
    return None


def _conflict(evidence, field):
    conflicts = evidence.setdefault("conflicts", [])
    if field not in conflicts:
        conflicts.append(field)


def _record_asin(scope, url, result, evidence, observations):
    match = _ASIN_PATH.search(urlsplit(url).path)
    if not match:
        return
    requested = match[1]
    if result.get("sku_basis") == "selected_asin":
        selected = result["sku"]
    else:
        # A direct SKU or the URL fallback may have won before selection was confirmed.
        markers = scope.select(f"{_ASIN_TITLE}, {_ASIN_CART}", limit=6)
        if not any(
            _inside_offer(node) and (node.get("data-csa-c-asin") or node.get("value")) != requested
            for node in markers
        ):
            return
        selected = selected_asin(scope, url, requested)
    if selected:
        evidence["selected_asin"] = selected
        if selected == result["sku"]:
            observations["sku"].update(canonical=selected, cart_form=selected)
    # The request is context, never another vote for the selected SKU.
    evidence["requested_asin"] = requested
    # A caller requesting just price or stock must still see the identity conflict.
    for field in ("sku", "price", "price_currency", "availability"):
        if field in result:
            _conflict(evidence, field)


def _form_identifier(scope, url, product_id):
    match = _PRODUCT_NUMBER.search(urlsplit(url).path)
    if not match or (product_id and product_id != match[1]):
        return None
    code = match[1]
    fields = scope.select(
        'form input[type="hidden" i]:is([name="productid" i], [name="product_id" i])', limit=25
    )
    if len(fields) == 25 or {_text(field.get("value")) for field in fields if _inside_offer(field)} != {code}:
        return None
    # A form can refer to a parent product. Require the same directory in a displayed image.
    for image in scope.select("img[src]", limit=40):
        try:
            path = urlsplit(image["src"]).path
        except ValueError:
            continue
        if code in path.split("/")[:-1] and _inside_offer(image):
            return code
    return None


def _displayed_codes(scope, lines, name, mpn):
    """Require sibling labels corroborated by the structured item and its displayed heading."""
    if len(lines) != 2 or lines[0].parent is not lines[1].parent:
        return None
    values = {}
    for line in lines:
        text = _text(_visible_text(line))
        if match := _PRODUCT_LABEL.match(text):
            values["code" if match["code"] else "number"] = text[match.end() :]
    code, number = values.get("code", ""), values.get("number", "")
    if (
        not re.fullmatch(r"[\w./ -]{2,80}", code)
        or code != mpn
        or not re.fullmatch(r"[\w./-]{2,80}", number)
        or code.split()[-1] != number
    ):
        return None
    headings = [h for h in scope.find_all("h1", limit=8) if _visible(h)]
    if len(headings) != 1 or headings[0].find_parent("article") is not lines[0].find_parent("article"):
        return None
    heading = _text(_visible_text(headings[0]))
    if heading != name or not re.search(r"(?<![\w./-])" + re.escape(number) + r"(?![\w./-])", heading):
        return None
    return code, number


def _complete_form_identity(scope, product_id, result, evidence, observations):
    labels = scope.find_all(string=_PRODUCT_LABEL, limit=17)
    if len(labels) == 17:
        return
    lines = [s.parent for s in labels if type(s) is NavigableString and _visible(s.parent)]
    if not lines:
        if not result.get("sku"):
            result.update(sku=product_id, sku_basis="product_form_url_and_image")
            evidence["sku"] = "product_form"
            observations["sku"] = {"product_form": product_id, "product_image": product_id}
        return

    # An unresolved product_id in the row would be projected back to SKU by synonym matching.
    observations["product_id"] = dict.fromkeys(("product_form", "product_image", "page_url"), product_id)
    pair = _displayed_codes(scope, lines, result.get("name"), result.get("mpn"))
    if not pair:
        if result.get("sku"):
            _conflict(evidence, "sku")
        elif result.get("product_id"):
            _conflict(evidence, "product_id")
        return
    code, number = pair
    result.update(product_id=product_id, product_number=number)
    evidence.setdefault("product_id", "product_form")
    evidence["product_number"] = "visible"
    observations["product_number"] = {"visible": number, "heading": number}
    if result.get("sku"):
        # A matching cart ID can already have been collected as a visible SKU.
        if result["sku"] != code:
            observations["sku"]["displayed_product_code"] = code
            _conflict(evidence, "sku")
        return
    result.update(sku=code, sku_basis="displayed_product_code")
    evidence["sku"] = "visible"
    observations["sku"] = {"visible": code, "json_ld_mpn": code}


def stock_variant_count(soup, url, control):
    """Confirm the control's two identifiers on the same variant, preserving leading zeros."""
    scripts = soup.select('script#__NEXT_DATA__[type="application/json"]', limit=2)
    if len(scripts) != 1:
        return 0
    try:
        data = json.loads(scripts[0].string or "")
        variants = data["props"]["pageProps"]["product"]["variants"]
    except (ValueError, RecursionError, KeyError, TypeError):
        return 0
    if not isinstance(variants, list) or not all(isinstance(v, dict) for v in variants):
        return 0
    matches = []
    for variant in variants:
        aliases = variant.get("aliases")
        if not isinstance(aliases, dict):
            return 0
        same_code = variant.get("displayCode") == control["productcode"]
        same_sku = aliases.get("skuId") == control["skuid"]
        if same_code != same_sku:
            return 0
        if same_code:
            matches.append(variant)
    if (
        len(matches) != 1
        or matches[0].get("title") != control["productname"]
        or matches[0].get("canonicalURL") != urlsplit(url).path
    ):
        return 0
    return len(variants)


def _unavailable_panel(scope, name, sku):
    label = re.compile(r"sku\s*[:#]?\s*" + re.escape(sku), re.I)
    for text in scope.find_all(string=_UNAVAILABLE, limit=12):
        if type(text) is not NavigableString or not _inside_offer(text.parent):
            continue
        if not _UNAVAILABLE.fullmatch(_node_text(text.parent)):
            continue
        # A standalone banner must share a local panel with the product heading and labeled SKU.
        panel = text.parent
        for _ in range(3):
            panel = panel.parent
            if not panel or panel.name in ("main", "body", "html", "[document]"):
                break
            headings = panel.find_all("h1", limit=2)
            if not headings:
                continue
            if len(headings) != 1 or _node_text(headings[0]) != name or not _inside_offer(headings[0]):
                break
            codes = {
                _node_text(node.parent)
                for node in panel.find_all(string=_SKU, limit=16)
                if type(node) is NavigableString and _inside_offer(node.parent)
            }
            if len(codes) == 1 and label.fullmatch(codes.pop()):
                return True
            break
    return False


def complete_offer_identity(scope, url, result, evidence, observations):
    """Preserve direct fields and record the basis for each fallback."""
    sku = result.get("sku")
    if sku:
        _record_asin(scope, url, result, evidence, observations)
    if result.get("price") and (not sku or (evidence.get("sku") == "visible" and sku.isdecimal())):
        code = _form_identifier(scope, url, result.get("product_id") or sku)
        if code and (not sku or code == sku):
            _complete_form_identity(scope, code, result, evidence, observations)

    sku = result.get("sku")
    if (
        sku
        and not result.get("availability")
        and result.get("name")
        and observations.get("sku", {}).get("json_ld") == sku
        and "sku" not in evidence.get("conflicts", ())
        and _unavailable_panel(scope, result["name"], sku)
    ):
        result.update(availability="OutOfStock", availability_basis="explicit_unavailable")
        evidence["availability"] = "visible"
        observations["availability"] = {"visible": result["availability"]}
