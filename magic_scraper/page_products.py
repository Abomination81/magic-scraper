"""Extract the main product from public, static markup and preserve field provenance."""

from __future__ import annotations

import json
import re
from decimal import Decimal
from urllib.parse import parse_qsl, urljoin, urlsplit

from bs4 import NavigableString

from .page_index import ProductIndex
from .product_gtin import note_gtin_evidence
from .offer_identity import (
    _ASIN_PATH,
    complete_offer_identity,
    offer_control,
    offer_document,
    selected_asin,
    stock_variant_count,
)
from .offer_labels import owns_label
from .offer_prices import buybox_price, displayed_item_price, item_currency, marketplace_minimum, panel_price
from .offer_status import (
    reconcile_offer_status,
    _matches_item as matches_offer_item,
    _visible_text as visible_offer_text,
)
from .product_offers import (
    _UNRELATED,
    _amount,
    _displayed,
    _hidden_by_class,
    _inside_offer,
    _node_text,
    visible_price_text,
    _offer_price,
    _one,
    _picker_conflict,
    _purchase_aside,
    _text,
    _variant_address,
    aggregate,
    associate_minimum,
    matching_offer,
    listing_details,
    confirmed_identifier,
    selected_variant,
    variant_by_offer,
    active_price_variant,
    inventory_status,
)


_PRODUCT = re.compile(r"(?:^|/)Product/?$", re.I)
_CURRENCY = re.compile(r"\b[A-Z]{3}\b")
_AVAILABILITY = {
    "instock": "InStock",
    "outofstock": "OutOfStock",
    "available": "InStock",
    "soldout": "OutOfStock",
    "sold": "OutOfStock",
    "notsold": "InStock",
    "preorder": "PreOrder",
    "backorder": "BackOrder",
    "limitedavailability": "LimitedAvailability",
    "discontinued": "Discontinued",
    "onlineonly": "OnlineOnly",
    "instoreonly": "InStoreOnly",
    "presale": "PreSale",
}
_IDENTIFIER = re.compile(
    r"^(?:SKU|product\s*(?:code|id)|article\s*(?:number|no\.?)|item\s*(?:number|no\.?|#)|model\s*#)(?:\s+[:#-]?\s*|[:#]\s*)",
    re.I,
)


def _sku_text(value):
    """Identifiers are opaque. Do not collapse spaces or truncate distinct codes to a shared prefix."""
    if isinstance(value, str):
        value = value.strip()
        return value if len(value) <= 500 else ""
    return _text(value)


def _stock(value):
    key = re.sub(r"[\s_-]+", "", _text(value).rstrip("/").rsplit("/", 1)[-1].lower())
    return _AVAILABILITY.get(key, "")


def _objects(value):
    return [v for v in (value if isinstance(value, list) else [value]) if isinstance(v, dict)]


def _is_product(data):
    types = data.get("@type")
    return any(_PRODUCT.search(_text(x)) for x in (types if isinstance(types, list) else [types]))


def _unit_offer(offer):
    # Resolve a single unit price only. A list price, a tax or a shipping rate
    # cannot safely stand in for the current offer.
    if not _amount(offer.get("price")):
        specs = [
            s
            for s in _objects(offer.get("priceSpecification"))
            if s.get("@type") in (None, "UnitPriceSpecification", "PriceSpecification")
            and not s.get("priceType")
            and _amount(s.get("price"))
        ]
        if len(specs) == 1:
            spec = specs[0]
            return {
                **offer,
                "price": spec["price"],
                "priceCurrency": spec.get("priceCurrency") or offer.get("priceCurrency"),
            }
    return offer


def _variant_keys(url):
    try:
        query = parse_qsl(urlsplit(url).query, keep_blank_values=True)
    except ValueError:
        return [""]
    return [value for key, value in query if key.casefold() == "variant"]


def _has_price_selection(scope, *, require_variant=False):
    return scope is not None and any(
        _inside_offer(panel, purchase_aside=_purchase_aside(panel))
        and not _hidden_by_class(panel)
        and (not require_variant or panel.find("product-variant") is not None)
        for panel in scope.css.iselect("product-price[selected]")
    )


def _unselected_product(item):
    return {
        "sku": _sku_text(item.get("sku")),
        "mpn": _text(item.get("mpn")),
        "name": _text(item.get("name")),
        "price": "",
        "price_currency": "",
        "availability": "",
        "_unselected_offers": True,
        "_unbound_variant": True,
    }


def _collection_variant(scope, url, address, key):
    """A collection may publish its offer at the canonical URL of the very same product."""
    target = urlsplit(url)
    path = re.fullmatch(r"/collections/[^/]+(/products/[^/]+)/?", target.path)
    if not path or scope is None:
        return False
    document = scope.find_parent("html") or scope
    links = document.select('link[rel~="canonical" i]', limit=2)
    if len(links) != 1 or not links[0].get("href") or links[0].parent.name != "head":
        return False
    try:
        canonical = urlsplit(urljoin(url, links[0]["href"]))
        offer_url = urljoin(url, address)
    except ValueError:
        return False
    return (
        canonical.scheme == target.scheme
        and canonical.netloc.lower() == target.netloc.lower()
        and canonical.path.rstrip("/") == path[1]
        and not canonical.fragment
        and (not canonical.query or parse_qsl(canonical.query, keep_blank_values=True) == [("variant", key)])
        and _variant_address(offer_url, canonical.geturl(), key)
    )


def _owns_offer(offer, sku, url, scope):
    owner = _sku_text(offer.get("sku"))
    if sku and owner and owner != sku:
        return False
    address = offer.get("url")
    if not url:
        return True
    requested = _variant_keys(url)
    if not address:
        return not (owner and requested)
    if not isinstance(address, str) or len(address) > 4096:
        return False
    keys = _variant_keys(address)
    if not keys and not requested:
        return True
    if len(keys) != 1 or not keys[0] or (requested and requested != keys):
        return False
    if not _variant_address(address, url, keys[0]) and not _collection_variant(scope, url, address, keys[0]):
        return False
    return scope is None or not _picker_conflict(scope, keys[0], sku or owner)


def _offer_stock(offers, sku, *, require_agreement):
    if len(offers) > 1 and require_agreement:
        # A variant can establish its own stock. Unidentified siblings must all agree.
        owned = [o for o in offers if sku and _sku_text(o.get("sku")) == sku]
        stock = {_stock(o.get("availability")) for o in owned or offers}
        return _one(stock) if len(stock) == 1 else ""
    # Unlabelled sellers of the same item can establish that at least one has stock.
    stock = {_stock(o.get("availability")) for o in offers}
    return "InStock" if "InStock" in stock else _one(stock)


def _is_aggregate(offer):
    types = offer.get("@type")
    return any(
        _text(value).rstrip("/").rsplit("/", 1)[-1] == "AggregateOffer"
        for value in (types if isinstance(types, list) else [types])
    ) or any(key in offer for key in ("lowPrice", "highPrice", "lowprice", "highprice"))


def _structured(item, scope=None, url=""):
    offers = [_unit_offer(o) for o in (_objects(item.get("offers")) or [item])]
    sku = _sku_text(item.get("sku"))
    selected_sku = None
    context = {}
    binding = active_price_variant(scope, url, sku, offers)
    if binding:
        offers = [binding[0]]
    elif (len(offers) > 1 and _variant_keys(url)) or _has_price_selection(
        scope, require_variant=len(offers) == 1 and not offers[0].get("url") and not offers[0].get("sku")
    ):
        # A failed selection cannot be retried using just the path or a generic amount.
        return _unselected_product(item)
    elif url and len(offers) > 1:
        matching = [o for o in offers if _same_product(url, o)]
        if len(matching) == 1 and all(o.get("url") and _sku_text(o.get("sku")) for o in offers):
            offers = matching
            selected_sku = _sku_text(offers[0].get("sku"))
    if len(offers) == 1 and not _owns_offer(offers[0], sku, url, scope):
        return _unselected_product(item)
    owners = [_sku_text(o.get("sku")) for o in offers]
    has_variants = len(set(owners)) > 1 or len({_text(o.get("url")) for o in offers}) > 1
    if sku and any(owners) and sku not in owners:
        return _unselected_product(item)
    currencies = {_text(o.get("priceCurrency")).upper() for o in offers}
    currency = _one(currencies)
    prices = {_amount(o.get("price")) for o in offers}
    if len(offers) == 1 and not any(prices):
        variants = _objects(offers[0].get("offers"))
        if len(variants) == 1 and variants[0].get("price") is not None:
            nested = _structured({**item, "offers": variants[0]}, scope, url)
            if _is_aggregate(offers[0]):
                nested["_unselected_offers"] = True
            return nested
        context = aggregate(offers[0])
    elif len(offers) > 1 and scope is not None and "" not in currencies:
        context = matching_offer(scope, offers, currency, sku=sku or _one(owners) or None)
        if not context and (shown := displayed_item_price(scope, sku, currency, prices)):
            context.update(price=shown, price_basis="displayed_offer")
        if context.get("price"):
            selected = context.get("price_currency", currency)
            candidates = [
                o
                for o in offers
                if _text(o.get("priceCurrency")).upper() == selected
                and _amount(o.get("price"))
                and Decimal(_amount(o["price"])) == Decimal(context["price"])
            ]
            if has_variants:
                if not sku or owners.count(sku) != 1:
                    return _unselected_product(item)
                owned = offers[owners.index(sku)]
                if owned not in candidates or not _owns_offer(owned, sku, url, scope):
                    return _unselected_product(item)
            if context.get("price_currency"):
                offers = candidates
                if not has_variants and len(offers) == 1 and not _owns_offer(offers[0], sku, url, scope):
                    return _unselected_product(item)
    if len(offers) > 1 or any(_is_aggregate(o) for o in offers):
        context["_unselected_offers"] = True
    if len(offers) > 1 and has_variants and not context.get("price"):
        context["_unbound_variant"] = True
    if binding:
        context["_variant_price"] = binding[1]
    stock = _offer_stock(offers, sku, require_agreement=has_variants or any(owners))
    if stock:
        context.pop("availability", None)
        context.pop("availability_basis", None)
    if url and not item.get("sku") and context.get("price_basis") == "range_minimum":
        # A slug number alone is not enough. Require the same identifier in the product image path.
        token = re.search(r"[-/](\d{5,18})(?:\.html?)?/?$", urlsplit(url).path)
        if token and token[1] in _text(item.get("image")).split("/"):
            context.update(sku=token[1], sku_basis="product_url_and_image")
    return {
        "sku": selected_sku or sku or _one(_sku_text(o.get("sku")) for o in offers),
        "sku_basis": "offer_url" if selected_sku else "",
        "mpn": _text(item.get("mpn")) or _one(_text(o.get("mpn")) for o in offers),
        "price": _one(prices)
        if len(offers) == 1 or (currency and len(currencies) == 1 and "" not in prices)
        else "",
        "price_currency": currency,
        "availability": stock,
        "name": _text(item.get("name")),
        **context,
    }


def _identity(url):
    try:
        parsed = urlsplit(url)
        return parsed.hostname, parsed.path.rstrip("/")
    except ValueError:
        return None


def _same_product(url, item):
    address = _text(item.get("url"))
    try:
        return bool(address and _identity(urljoin(url, address)) == _identity(url))
    except ValueError:
        return False


def _group_offer(group, variants, scope, url):
    """Only share facts that hold without selecting a particular variant."""
    address = _text(group.get("url"))
    if not _same_product(url, group) or urlsplit(urljoin(url, address)).query != urlsplit(url).query:
        return {}
    members = group.get("hasVariant")
    if not isinstance(members, list) or len(members) != len(variants) or len(variants) < 2:
        return {}
    offers = []
    for variant in variants:
        choices = _objects(variant.get("offers"))
        if len(choices) != 1 or not _owns_offer(choices[0], _sku_text(variant.get("sku")), url, scope):
            return {}
        offers.append(_unit_offer(choices[0]))
    result = {}
    stock = {_stock(offer.get("availability")) for offer in offers}
    if len(stock) == 1 and "" not in stock:
        result.update(availability=stock.pop(), availability_basis="all_variants")
    currencies = {_text(offer.get("priceCurrency")).upper() for offer in offers}
    amounts = [_amount(offer.get("price")) for offer in offers]
    if len(currencies) == 1 and all(currencies) and all(amounts):
        currency = currencies.pop()
        controls = [node for node in scope.select(".product-buy-widget", limit=16) if _inside_offer(node)]
        sku = _sku_text(group.get("sku") or group.get("productGroupID"))
        shown = matching_offer(
            controls[0] if len(controls) == 1 else scope, offers, currency, sku=sku or None
        )
        if shown.get("price_basis") == "displayed_from" and Decimal(shown["price"]) == min(
            map(Decimal, amounts)
        ):
            result.update(shown, price_currency=currency)
    return result


def _json_product(items, url, scope):
    # Only follow unambiguous local references. Never request an @id.
    graph = {}
    for node in items:
        if isinstance(node, dict) and (ref := _text(node.get("@id"))) and len(node) > 1:
            graph[ref] = node if ref not in graph else None

    def resolve(node):
        target = graph.get(_text(node.get("@id")))
        return {**target, **node} if target else node

    def product(node):
        node = resolve(node)
        offers = [resolve(offer) for offer in _objects(node.get("offers"))]
        return {**node, "offers": offers} if offers else node

    products = []
    variants = []
    groups = []
    for data in items:
        if not isinstance(data, dict):
            continue
        primary = [product(item) for item in _objects(data.get("mainEntity")) if _is_product(resolve(item))]
        if len(primary) == 1:
            return _structured(primary[0], scope, url)
        if _is_product(data):
            products.append(product(data))
        elif _text(data.get("@type")).rsplit("/", 1)[-1] == "ProductGroup":
            groups.append(data)
            variants.extend(
                product(row) for row in _objects(data.get("hasVariant")) if _is_product(resolve(row))
            )
    if variants:
        active = selected_variant(scope, url, variants)
        if active:
            return _structured(active, scope, url)
        if not products and len(groups) == 1 and len(variants) == len(groups[0]["hasVariant"]):
            if matched := variant_by_offer(scope, url, variants):
                return _structured(matched, scope, url)
        # A matching path alone cannot select a sibling after an explicit choice failed.
        if _has_price_selection(scope):
            return _unselected_product({})
        if _variant_keys(url):
            return {}
        selected = [v for v in variants if _same_product(url, v)]
        if len(selected) > 1:
            selected = [
                v for v in selected if urljoin(url, _text(v.get("url"))).split("#")[0] == url.split("#")[0]
            ]
        if len(selected) == 1:
            return _structured(selected[0], scope, url)
        if not products and len(groups) == 1:
            return _group_offer(groups[0], variants, scope, url)
    if len(products) > 1 and _has_price_selection(scope):
        return _unselected_product({})
    if len(products) > 1:
        exact = [item for item in products if _same_product(url, item)]
        if len(exact) == 1:
            products = exact
    if len(products) == 1:
        return _structured(products[0], scope, url)
    if not products:
        events = [
            record
            for record in items
            if isinstance(record, dict)
            and _text(record.get("@type")).rsplit("/", 1)[-1] == "Event"
            and _objects(record.get("offers"))
            and _same_product(url, record)
        ]
        if len(events) == 1:
            return _structured(product(events[0]), scope, url)
    if len(products) > 1:
        # Multiple variants can establish a shared price, never an arbitrary variant SKU.
        variants = [_structured(item) for item in products]
        names = {row["name"] for row in variants}
        if len(names) == 1 and all(names):
            common = {
                k: _one(row.get(k) for row in variants)
                for k in ("price", "price_currency", "sku", "availability", "name")
            }
            for key in ("price", "price_currency", "sku"):
                if any(not row[key] for row in variants):
                    common[key] = ""
            if len({row["price_currency"] for row in variants}) != 1:
                common["price"] = ""
            if any(not row["availability"] for row in variants):
                common["availability"] = ""
            common["_unselected_offers"] = True
            return common
    return {}


def _referencing_product(soup, outer):
    """Resolve the root only when every alternate product belongs to its explicit references."""
    roots = [s for s in outer if s.has_attr("itemref") and not s.has_attr("itemprop")]
    if len(roots) != 1 or len(outer) > 48:
        return None
    root = roots[0]
    refs = root["itemref"]
    names = set(refs.split() if isinstance(refs, str) else refs)
    if not 1 <= len(names) <= 32 or root.get("id") in names:
        return None
    referenced = soup.find_all(id=list(names), limit=33)
    if len({n["id"] for n in referenced}) != len(referenced):
        return None
    for item in outer:
        if item is root:
            continue
        if not any(n.get("id") in names for n in (item, *item.parents)):
            return None
        if item.find(itemprop="offers") or item.find(itemprop="price"):
            return None
    return root if root.find(itemprop="offers") else None


def _primary_identifier(tag):
    """Apply the same ownership check to structured identifiers and visible labels."""
    if not _inside_offer(tag):
        return False
    product = None
    for node in (tag, *tag.parents):
        if _UNRELATED.search(node.get("itemprop", "")):
            return False
        if _PRODUCT.search(node.get("itemtype", "")):
            if product is not None:
                return False
            product = node
    return True


def _microdata(soup, sku=None):
    selected_root = None
    scopes = soup.find_all(itemtype=_PRODUCT, limit=50)
    if len(scopes) > 1:
        outer = [s for s in scopes if s.find_parent(itemtype=_PRODUCT) is None]
        scopes = (
            outer
            if len(outer) == 1
            else [s for s in outer if s.find("h1") is not None or s.find("h2", itemprop="name") is not None]
        )
        if not scopes and (linked := _referencing_product(soup, outer)):
            scopes = [linked]
        if len(scopes) != 1:
            return {}, None
        if len(outer) > 1:
            selected_root = scopes[0]
    scope = scopes[0] if scopes else soup
    props = {}
    for tag in scope.find_all(itemprop=True, limit=500):
        prop = tag.get("itemprop", "").lower()
        if prop not in ("price", "pricecurrency", "availability", "sku", "productid"):
            continue
        if scopes and tag.find_parent(itemtype=_PRODUCT) is not scope:
            continue
        if prop in ("sku", "productid") and not _primary_identifier(tag):
            continue
        if tag.find_parent(itemprop=re.compile("shipping|delivery|review|recommend|related", re.I)):
            continue
        if prop in ("price", "pricecurrency") and not owns_label(tag, sku, descendants=True):
            continue
        data = _node_text(tag)
        if prop == "productid":
            # Keep an explicitly labelled identifier on its own line, separate from the item name.
            data = _text(
                tag.get("content") or next((s.strip() for s in tag.get_text().splitlines() if s.strip()), "")
            )
            if not re.fullmatch(r"[\w./-]{2,80}", data):
                continue
        if prop == "price" and not _amount(data):
            data = _one(
                _amount(_node_text(node))
                for node in tag.select(
                    '.special-price .price, [data-price-type="finalPrice"] .price, ins', limit=12
                )
                if _displayed(node)
            )
        if prop == "sku":
            shown = _sku_text(tag.get_text())
            data = _sku_text(tag.get("content") or tag.get("href") or shown)
            if shown and "/" in shown and shown.replace("/", "") == data:
                data = shown
        props.setdefault(prop, set()).add(data)
    return {
        "price": _one(_amount(v) for v in props.get("price", [])),
        "price_currency": _one(props.get("pricecurrency", [])),
        "sku": _one(props.get("sku", [])),
        "product_id": _one(props.get("productid", [])),
        "availability": _one(_stock(v) for v in props.get("availability", [])),
    }, selected_root


_SKU_META = ("product:retailer_item_id", "product:sku", "product:retailer_part_no", "product:mfr_part_no")


def _metadata(soup):
    meta = {}
    for node in soup.find_all("meta", limit=200):
        key = (node.get("property") or node.get("name") or "").lower()
        if key.startswith(("product:", "og:")):
            value = _sku_text(node.get("content")) if key in _SKU_META else _text(node.get("content"))
            if key.endswith(":price:currency") and not _CURRENCY.fullmatch(value.upper()):
                continue
            meta[key] = value
    return {
        "sku": next((meta[k] for k in _SKU_META if meta.get(k)), None),
        "price": _amount(
            meta.get("product:sale_price:amount")
            or meta.get("product:price:amount")
            or meta.get("og:price:amount")
            or meta.get("og:price")
        ),
        "price_currency": meta.get("product:price:currency") or meta.get("og:price:currency"),
        "availability": _stock(meta.get("product:availability") or meta.get("og:availability")),
        "name": meta.get("og:title"),
    }


_DETAIL_LAYER = re.compile(
    r"(?:^|[;\n])[ \t]*(?:var\s+)?(?:window\.)?dataLayer\s*(?:=\s*|\.push\(\s*)(?=[{\[])"
)


def _commerce_detail(soup):
    """Accept bounded JSON product detail events only. Skip carts, impressions and executable code."""
    decoder = json.JSONDecoder()
    product = None
    budget = 2_000_000
    for script in soup.find_all("script", src=False, limit=150):
        text = script.string or ""
        if "dataLayer" not in text or '"ecommerce"' not in text:
            continue
        budget -= len(text)
        if budget < 0:
            break
        for match in _DETAIL_LAYER.finditer(text):
            # Limit work even for repeated malformed or overlapping literals.
            budget -= min(len(text) - match.end(), 100_000)
            if budget < 0:
                return {}
            try:
                obj, end = decoder.raw_decode(text[match.end() : match.end() + 100_000])
            except (ValueError, RecursionError):
                continue
            suffix = text[match.end() + end : match.end() + end + 64].lstrip()
            if suffix and not suffix.startswith((";", ")")):
                continue
            for event in _objects(obj):
                commerce = event.get("ecommerce")
                if not isinstance(commerce, dict):
                    continue
                detail = commerce.get("detail")
                if event.get("event") == "view_item":
                    rows = _objects(commerce.get("items"))
                elif isinstance(detail, dict):
                    rows = _objects(detail.get("products"))
                else:
                    continue
                if len(rows) != 1:
                    return {}
                row = rows[0]
                stock = row.get("availability")
                current = {
                    "sku": _sku_text(row.get("sku")),
                    "price": _amount(row.get("price")),
                    "price_currency": _text(
                        row.get("currency") or commerce.get("currency") or commerce.get("currencyCode")
                    ),
                    "availability": ("InStock" if stock else "OutOfStock")
                    if isinstance(stock, bool)
                    else _stock(stock),
                }
                if product is not None and product != current:
                    return {}
                product = current
    return product or {}


def _marked_sale(scope, advertised, sku):
    """A visible sale price alongside a marked original carries stronger evidence than stale metadata."""
    if not advertised:
        return ""
    # A related item or floating preview can repeat exactly the same list price.
    # Only compare the amount and discount within the main offer in that case.
    offer_prices = [
        node
        for node in scope.select('[itemprop="price"]', limit=100)
        if owns_label(node, sku, descendants=True)
        and (value := _amount(_node_text(node)))
        and Decimal(value) == Decimal(advertised)
    ]
    if len(offer_prices) == 1:
        parent = offer_prices[0].find_parent(itemtype=re.compile(r"/Offer/?$", re.I))
        if parent:
            scope = parent
    originals = [
        tag
        for tag in scope.select(".original-price, .old-price, .list-price, .product-price del", limit=100)
        if _displayed(tag)
        and owns_label(tag, sku, descendants=True)
        and (amount := _amount(_node_text(tag)))
        and Decimal(amount) == Decimal(advertised)
    ]
    if len(originals) != 1:
        return ""
    original = originals[0]
    block = original.parent
    for _ in range(3):
        if not block or block.name in ("html", "body", "[document]"):
            break
        sale = _one(
            _amount(_node_text(tag))
            for tag in block.select(".current-price, .sale-price, ins", limit=16)
            if _displayed(tag)
            and tag is not original
            and tag.find_parent(["del", "s"]) is None
            and owns_label(tag, sku, descendants=True)
        )
        if sale and Decimal(sale) < Decimal(advertised):
            return sale
        if block is scope:
            break
        block = block.parent
    return ""


def _visible_price_label(node, sku):
    if node.get("content") or node.get("href"):
        return _node_text(node) if owns_label(node, sku, descendants=True) else ""
    return visible_price_text(node, sku=sku)


def _catalogue_offer(index, sku):
    """A catalogue can repeat the same price and status classes in related-item cards."""
    panels = index.select(".product_main", limit=2)
    if len(panels) != 1 or not _inside_offer(panels[0]):
        return {}
    panel = panels[0]
    labels = []
    for selector in ("h1", ".price_color", ".availability"):
        nodes = panel.select(":scope > " + selector, limit=2)
        if len(nodes) != 1 or not _displayed(nodes[0]):
            return {}
        if selector == ".price_color" and not owns_label(nodes[0], sku, descendants=True):
            return {}
        labels.append(_node_text(nodes[0]))
    name, value, status = labels
    amount = _amount(value)
    currency = _display_currency([value], amount) if amount else ""
    if not name or not currency:
        return {}
    if re.fullmatch(r"in stock(?: \([1-9][0-9]* available\))?", status, re.I):
        stock = "InStock"
    elif re.fullmatch(r"out of stock|sold out", status, re.I):
        stock = "OutOfStock"
    else:
        return {}
    return {"price": amount, "price_currency": currency, "availability": stock}


def _visible(scope, url, index, sku=None):
    result = _catalogue_offer(index, sku)
    labeled_sku = _one(
        _sku_text(n.get("content") or n.get("href") or n.get_text())
        for n in index.select(".product.attribute.sku .value", limit=20)
        if _primary_identifier(n)
    )
    if labeled_sku and len(labeled_sku) <= 80:
        result["sku"] = labeled_sku
    for selector in (
        '#descItemNumber, #itemNumber, #detail-adno, .product-code, .product-code-display, [data-qa-qualifier="product-reference"], .product-reference',
        ".sku, .product-sku, .product__sku, .product-id, .element-article, .detail-adno, .deal_tag_num",
    ):
        values = (
            _IDENTIFIER.sub("", _node_text(n)).split(":")[-1].strip()
            for n in index.select(selector, limit=24)
            if _primary_identifier(n)
        )
        code = _one(v for v in values if re.fullmatch(r"[\w./-]{1,80}", v) and any(c.isdigit() for c in v))
        if code and not result.get("sku"):
            result["sku"] = code
            break
    path = urlsplit(url).path
    host = urlsplit(url).hostname or ""
    asin = _ASIN_PATH.search(path) if host.startswith(("www.amazon.", "amazon.")) else None
    asin_labels = set()
    if "sku" not in result or asin:
        labeled = set()
        if scope.get("data-sku") and _primary_identifier(scope):
            labeled.add(_sku_text(scope.get("data-sku")))
        for text in scope.find_all(string=_SKU_LABEL, limit=30):
            if text.parent.name in ("script", "style", "template", "noscript"):
                continue
            if not _primary_identifier(text.parent):
                continue
            heading = text.parent
            for _ in range(3):
                if not heading or heading.name in ("body", "html"):
                    break
                line = heading.get_text(" ", strip=True)
                if len(line) > 100:
                    break
                match = _SKU_LABEL.fullmatch(line)
                if match and match[1] and any(v.isdigit() for v in match[1]):
                    labeled.add(match[1])
                    if asin and re.match(r"\s*[〈(]?asin\b", line, re.I):
                        asin_labels.add(match[1])
                    break
                heading = heading.parent
        if not labeled and not result.get("sku"):
            labeled.update(
                v
                for n in index.select(".product-color span, [data-sku]", limit=35)
                if _primary_identifier(n)
                and (
                    (v := _sku_text(n.get("data-sku")))
                    or ((v := _node_text(n)) and re.fullmatch(r"\d{3,6}/\d{2,5}", v))
                )
            )
        if len(labeled) == 1 and not result.get("sku"):
            result["sku"] = labeled.pop()
    if asin and asin_labels == {asin[1]} and result.get("sku") == asin[1]:
        result["sku_basis"] = "amazon_asin_label"
    if not result.get("sku") and (explicit := confirmed_identifier(scope, url)):
        result.update(sku=explicit, sku_basis="attribute_and_url")
    # An explicit product parameter is stronger than an unrelated number in a URL slug.
    identifiers = {
        value
        for key, value in parse_qsl(urlsplit(url).query[:8000])
        if key.casefold() in ("sku", "productid", "product_id", "pid")
        and re.fullmatch(r"[\w.-]{2,80}", value)
    }
    if len(identifiers) == 1 and not result.get("sku"):
        result.update(sku=identifiers.pop(), sku_basis="url_parameter")
    if not result.get("sku"):
        forms = index.select('form[action*="basket" i], form[action*="cart" i]', limit=50)
        codes = {
            _sku_text(n.get("value"))
            for form in forms
            for n in form.select('input[name="productid" i],input[name="sku" i]', limit=3)
        }
        # Related product forms may occur on the same page. Require a matching page identifier.
        matched = [c for c in codes if len(c) >= 4 and path.rstrip("/").endswith(("/" + c, "-" + c))]
        if len(matched) == 1:
            result["sku"] = matched[0]
    if not result.get("sku"):
        if host.endswith(".craigslist.org") and (posting := re.search(r"/(\d+)\.html$", path)):
            result.update(sku=posting[1], sku_basis="craigslist_post_url")
        elif host.startswith(("www.ebay.", "ebay.")) and (
            listing := re.search(r"/itm/(?:[^/]+/)?(\d{9,15})/?$", path)
        ):
            result.update(sku=listing[1], sku_basis="ebay_item_url")
        elif asin:
            if selected := selected_asin(scope, url, asin[1]):
                result.update(sku=selected, sku_basis="selected_asin")
            else:
                result.update(sku=asin[1], sku_basis="amazon_asin_url")
    sku = sku or result.get("sku")
    cards = index.select("[data-sku]", limit=2)
    card = scope if scope.has_attr("data-sku") else cards[0] if len(cards) == 1 else None
    if card is not None and _displayed(card) and result.get("sku") == _sku_text(card.get("data-sku")):
        if price := _amount(card.get("data-sale-price") or card.get("data-price")):
            result["price"] = price
        if stock := _stock(card.get("data-stock-status") or card.get("data-availability")):
            result["availability"] = stock
    for selector in (
        ".pricing .gtmActualPrice, #price-list > li.price:not(.price-tax)",
        "#priceblock_dealprice, #priceblock_saleprice, .special-price .price",
        "#priceblock_ourprice, #price_inside_buybox, #priceblock_pospromoprice",
        ".sale-price, .special-price, .current-price, .price-current, .product-price, .main-price, [class$='-currentprice'], .price.has-type > strong, [class$='-pricenew']",
    ):
        matches = [n for n in index.select(selector, limit=24) if _displayed(n)]
        labels = [_visible_price_label(n, sku) for n in matches]
        found = _one(_amount(text) for text in labels)
        if found:
            if "price" not in result:
                result["price"] = found
                if unit := _display_currency(labels, found):
                    result["price_currency"] = unit
            break
    # Some stores put the final unit price directly on the purchase control.
    purchase_prices = {
        amount
        for node in index.select("[price][name], [data-price][data-product-name]", limit=40)
        if _displayed(node)
        and not node.has_attr("disabled")
        and node.get("aria-disabled") != "true"
        and re.fullmatch(r"купить|buy now|add to (?:basket|cart)|acheter", _node_text(node), re.I)
        and (amount := _amount(node.get("price") or node.get("data-price")))
    }
    if len(purchase_prices) == 1:
        result.setdefault("price", purchase_prices.pop())
        result.setdefault("availability", "InStock")
    labels = index.select(".product-info-main .product-info-stock-sku .stock", limit=8)
    if not any(_displayed(node) for node in labels):
        labels = index.select(
            "#availability, .stock-status, .product-availability, [data-stock-status], .pricing .availability.available",
            limit=16,
        )
    label = _one(
        _text(n.get("data-stock-status")) or _node_text(n) for n in labels if _displayed(n)
    ).casefold()
    if not label and not any(_displayed(n) for n in labels):
        # A stock banner can repeat the same status in nested, differently worded labels.
        states = set()
        for node in index.select(".product-info-main .stock:is(.available,.unavailable)", limit=16):
            if not _inside_offer(node):
                continue
            for text in node.find_all(string=True, limit=24):
                if type(text) is NavigableString and _inside_offer(text.parent):
                    state = _stock(_text(str(text)).casefold().removeprefix("temporarily "))
                    if state:
                        states.add(state)
        label = _one(states).casefold()
    if "price" not in result:
        # In localized tables the currency unit often follows a separate amount cell.
        amounts = set()
        for node in scope.find_all(string=re.compile(r"(?:最低價|特價|售價)"), limit=16):
            if node.parent.name in ("script", "style", "template") or not _displayed(node.parent):
                continue
            if "建議售價" in node:
                continue
            block = node.find_parent(["td", "p", "div", "li"]) or node.parent
            if not owns_label(block, sku, descendants=True):
                continue
            line = _text(block.get_text(" ", strip=True))
            if len(line) < 80 and (match := re.search(r"(\d[\d.,]*)\s*元", line)):
                amounts.add(_amount(match[1]))
        if amount := _one(amounts):
            result["price"] = amount
    if re.search(
        r"out of stock|not in stock|sold out|currently unavailable|nicht verfügbar|non disponibile|indisponible",
        label,
    ):
        result["availability"] = "OutOfStock"
    elif re.search(
        r"in stock|auf lager|disponibilit[àa](?: immediata|:\s*solo \d+)|en stock|habituellement expédié|disponibile",
        label,
    ):
        result["availability"] = "InStock"
    elif _stock(label):
        result["availability"] = _stock(label)
    elif "availability" not in result and any(
        offer_control(n)
        for n in index.select(
            ':is(button,input[type="submit"],img[alt="add to cart" i],a):not([disabled]):not([aria-disabled="true"]):is([id*="addtocart" i],[class*="addtocart" i],[class*="add-to-cart" i],[id*="add-to-cart" i],[class*="add-to-basket" i],[data-test*="add-to" i],#buy_btn,#buy-btn,.buyBtn > a)',
            limit=24,
        )
    ):
        result["availability"] = "InStock"
        result["availability_basis"] = "purchase_control"
    if "availability" not in result:
        purchase = re.compile(
            r"add to (?:cart|bag|basket)|buy now|ajouter au panier|in den warenkorb|añadir al carrito|aggiungi al carrello|do košíka|kupi|купить|바로구매|加入購物車",
            re.I,
        )
        buttons = index.select(
            'button:not([disabled]):not([aria-disabled="true"]),a:is([role="button"],[data-price]):not([aria-disabled="true"])',
            limit=100,
        )
        if any(purchase.fullmatch(_text(b.get_text(" ", strip=True))) and offer_control(b) for b in buttons):
            result["availability"] = "InStock"
            result["availability_basis"] = "purchase_control"
    if result.get("availability_basis") == "purchase_control" and scope.select_one(
        'form[id*="add-to-cart" i] input[type="radio"][name^="attributes"]'
    ):
        # A form for several editions establishes an order path, not stock for the selected edition.
        result.pop("availability")
        result.pop("availability_basis")
        result["order_option"] = "configurable"
    return result


_SKU_LABEL = re.compile(
    r"\s*[〈(]?(?:sku|asin|product code|item (?:number|no\.?)|article number|ref\.?|post id|商品編號|딜번호|"
    r"bestellnummer|artikelnummer|id produto|código do produto|référence|šifra)"
    r"(?:\s*[:：#]\s*|\s+-\s+|\s+|$)([\w./-]+)?[〉)]?\s*",
    re.I,
)


def _has_discontinued_notice(scope, sku):
    heading = scope.find("h1")
    primary = heading.find_parent("article") if heading else None
    for tag in scope.select(
        ".message_negative, .product-status, .product-end, .discontinued, .definitively_unavailable_eol, [role='alert']",
        limit=24,
    ):
        # A notice in a separate article needs its own link to the priced item.
        article = tag if tag.name == "article" else tag.find_parent("article")
        if article is not None and heading is not None and article is not primary:
            if not sku or sku not in (article.get("data-sku"), article.get("data-asin")):
                continue
        if matches_offer_item(tag, sku, require_id=False) and re.search(
            r"\b(?:this product has been discontinued|product discontinued|no longer for sale|predaj produktu skončil|non più acquistabile)\b",
            " ".join(visible_offer_text(tag).split()),
            re.I,
        ):
            return True
    return False


def _confirmed_catalog_sku(soup, scope, url, items, ld, meta):
    """Separate a catalog record ID only when the primary product and labeled SKU are unambiguous."""
    record = meta.get("sku")
    if not record or not record.isascii() or not record.isdecimal() or record == ld.get("sku"):
        return ""
    tags = soup.find_all("meta", limit=201)
    identifiers = [(tag.get("property") or tag.get("name") or "").lower() for tag in tags]
    if len(tags) > 200 or [k for k in identifiers if k in _SKU_META] != ["product:retailer_item_id"]:
        return ""
    products = [item for item in items if isinstance(item, dict) and _is_product(item)]
    if len(products) != 1 or products[0].get("url") != url or products[0].get("sku") != ld.get("sku"):
        return ""
    product = products[0]
    offers = _objects(product.get("offers"))
    if product.get("hasVariant") or product.get("isVariantOf") or len(offers) != 1:
        return ""
    if offers[0].get("sku", ld["sku"]) != ld["sku"] or offers[0].get("url", url) != url:
        return ""
    panels = scope.select(".product.product-type-simple[id^='product-']", limit=2)
    if len(panels) != 1 or panels[0].get("id") != "product-" + record:
        return ""
    panel = panels[0]
    # The product itself may carry shipping-taxable. Restrict the evidence to its direct summary.
    if not _inside_offer(panel.parent) or _UNRELATED.search(
        " ".join(c for c in panel.get("class", []) if c != "shipping-taxable")
    ):
        return ""
    headings = panel.select(":scope > .summary > h1", limit=2)
    if len(headings) != 1 or not _displayed(headings[0]) or _node_text(headings[0]) != ld.get("name"):
        return ""
    labels = panel.select(".sku", limit=2)
    if len(labels) != 1 or not _displayed(labels[0]):
        return ""
    label = labels[0]
    if (
        len(label.contents) != 1
        or type(label.contents[0]) is not NavigableString
        or label.string != ld["sku"]
    ):
        return ""
    if (
        label is not headings[0].parent.select_one(":scope > .product_meta > .sku_wrapper > .sku")
        or str(label.previous_sibling).strip() != "SKU:"
    ):
        return ""
    # An alternate product resource independently binds the DOM ID to the retailer record.
    links = soup.select('link[rel~="alternate"][type="application/json"]', limit=2)
    expected = urljoin(url, "/wp-json/wp/v2/product/" + record)
    return str(label.string) if len(links) == 1 and links[0].get("href") == expected else ""


def _unverified_stock_style(style: str) -> bool:
    # Clearing a conflicting identifier needs stronger evidence than extracting
    # a candidate. Leave the conflict intact for styles we cannot evaluate.
    for declaration in style.casefold().split(";"):
        if not declaration.strip():
            continue
        key, _, value = declaration.partition(":")
        value = re.sub(r"!\s*important\s*$", "", value).strip()
        if key.strip() != "opacity" or not re.fullmatch(
            r"\+?(?:[0-9]+|[0-9]*\.[0-9]+)(?:e[+-]?[0-9]+)?%?", value
        ):
            return True
        # A value below a single 8-bit alpha step cannot provide reliable
        # visible corroboration, even if Python represents it as positive.
        opacity = float(value.removesuffix("%")) / (100 if value.endswith("%") else 1)
        if not 1 / 255 <= opacity <= 1:
            return True
    return False


def _visible_stock_control(control):
    """Only the store stock component can bind a display code to an offer."""
    if control.name != "jl-store-stock" or control.get("isdisabled") != "false":
        return False
    if control.get("isloading") == "true":
        # Before rendering, the component itself carries the two identifiers.
        if control.contents or control.parent.get("aria-busy") != "true" or not control.get("buttontext"):
            return False
        node = control
    else:
        buttons = control.find_all("button", limit=2)
        if len(buttons) != 1 or buttons[0].get("type") != "button":
            return False
        node = buttons[0]
        if not control.get("buttontext") or visible_offer_text(node) != control["buttontext"]:
            return False
    if not _displayed(node) or _hidden_by_class(node):
        return False
    return not any(
        parent.has_attr("inert")
        or parent.has_attr("disabled")
        # Serialized markup cannot establish the :popover-open state.
        or parent.has_attr("popover")
        or parent.get("aria-disabled", "").strip().casefold() == "true"
        or parent.get("type", "").strip().casefold() == "hidden"
        or parent.name == "datalist"
        or (parent.name in ("dialog", "details") and not parent.has_attr("open"))
        or _unverified_stock_style(parent.get("style", ""))
        for parent in (node, *node.parents)
    )


def _discontinued_codes(soup, scope, url, items, ld, visible):
    """A labelled product code can be a display identifier separate from the offer SKU."""
    code = visible.get("sku")
    name = ld.get("name")
    if not code or not name or visible.get("sku_basis") or code == ld.get("sku"):
        return {}
    controls = scope.select("[skuid], [productcode]", limit=2)
    if len(controls) != 1 or not _visible_stock_control(controls[0]):
        return {}
    control = controls[0]
    sku = control.get("skuid")
    title = control.get("productname")
    if not sku or sku == code or not title or control.get("productcode") != code:
        return {}
    headings = scope.find_all("h1", limit=2)
    labels = scope.find_all(string=_SKU_LABEL, limit=2)
    links = soup.select('link[rel~="canonical" i]', limit=2)
    if (
        len(links) != 1
        or links[0].get("href") != url
        or len(headings) != 1
        or _node_text(headings[0]) != name
        or len(labels) != 1
        or _node_text(labels[0].parent) != f"Product code: {code}"
        or scope.select_one(".sku, .product-sku, .product__sku, [data-sku], [itemprop=sku]")
    ):
        return {}
    for node in (control, headings[0], labels[0].parent):
        if not _primary_identifier(node) or not matches_offer_item(node, sku, require_id=False):
            return {}
    count = stock_variant_count(soup, url, control)
    observations = {"product_code": dict.fromkeys(("visible", "stock_control", "variant_state"), code)}
    if count > 1 and ld.get("_unbound_variant") and not ld.get("sku") and title.startswith(name + ", "):
        # A default size's display code does not identify the whole unselected range.
        return observations
    if count != 1 or title != name or sku != ld.get("sku") or ld.get("_unselected_offers"):
        return {}
    products = [item for item in items if isinstance(item, dict) and _is_product(item)]
    if len(products) != 1 or products[0].get("url") != url or products[0].get("name") != name:
        return {}
    product = products[0]
    offer = product.get("offers")
    if (
        product.get("hasVariant")
        or product.get("isVariantOf")
        or product.get("sku")
        or not isinstance(offer, dict)
        or offer.get("@type") != "Offer"
        or offer.get("sku") != sku
        or offer.get("url") != url
        or _stock(offer.get("availability")) != "Discontinued"
    ):
        return {}
    observations["sku"] = dict.fromkeys(("stock_control", "variant_state"), sku)
    return observations


def _product_scope(soup):
    for main in soup.find_all("main", limit=10):
        if _displayed(main):
            return main
    return soup


def product_details(soup, url, page):
    """Only create a separate product section when the page carries product-specific evidence."""
    scope = _product_scope(soup)
    ld = _json_product(page.sections.get("json_ld", []), url, scope)
    selected = offer_document(soup, scope, ld)
    if selected is not soup:
        soup = selected
        scope = _product_scope(soup)
    micro, selected_root = _microdata(soup, ld.get("sku") or None)
    if selected_root is not None:
        scope = selected_root
    meta = _metadata(soup)
    index = ProductIndex(scope)
    price_sku = ld.get("sku") or micro.get("sku") or meta.get("sku") or None
    visible = _visible(scope, url, index, price_sku)
    if ld.get("sku_basis") == "offer_url" and visible.get("sku") and visible["sku"] == ld.get("mpn"):
        visible["mpn"] = visible.pop("sku")
        visible.pop("sku_basis", None)
    extra = listing_details(scope, url, visible, ld, soup, index=index)
    if ld.get("availability") or micro.get("availability") or meta.get("availability"):
        visible.pop("availability_basis", None)
    visible.update(extra)
    if extra.get("price"):
        visible.pop("price_currency", None)
    detail = _commerce_detail(soup)
    record_id = ""
    observations = {}
    if (
        ld.get("availability") == "Discontinued"
        and not any(fields.get("price") or fields.get("sku") for fields in (micro, meta, detail))
        and not (ld.get("price") or visible.get("price"))
    ):
        observations = _discontinued_codes(soup, scope, url, page.sections.get("json_ld", []), ld, visible)
        if observations:
            visible.pop("sku")
    if ld.get("sku") and all(
        not fields.get("sku") or fields["sku"] == ld["sku"] for fields in (visible, micro, detail)
    ):
        if code := _confirmed_catalog_sku(soup, scope, url, page.sections.get("json_ld", []), ld, meta):
            record_id = meta.pop("sku")
            visible["sku"] = code
    result = {}
    evidence = {}
    if binding := ld.pop("_variant_price", None):
        evidence["variant_price"] = binding
    if ld.pop("_unselected_offers", False):
        evidence["unselected_offers"] = True
    if ld.pop("_unbound_variant", False):
        if not ld.get("price"):
            evidence["price_excluded"] = "unselected_offer"
        # A generic label can be read again outside matching_offer, including via microdata.
        for fields in (visible, micro, meta, detail, extra):
            for field in ("price", "price_currency", "price_basis", "availability", "availability_basis"):
                fields.pop(field, None)
    inventory = inventory_status(soup, ld) if ld.get("availability") == "BackOrder" else {}
    if inventory:
        result["availability"] = inventory["availability"]
        evidence["availability"] = "inventory"
    for field in ("price", "availability"):
        if field + "_basis" in extra:
            result[field] = extra[field]
            evidence[field] = "visible"
    advertised = ld.get("price") or micro.get("price") or meta.get("price")
    if sale := _marked_sale(scope, advertised, price_sku or visible.get("sku")):
        result["price"] = sale
        visible["price"] = sale
        evidence["price"] = "visible"
    if visible.get("sku"):
        result["sku"] = visible["sku"]
        if visible.get("sku_basis"):
            result["sku_basis"] = visible["sku_basis"]
        evidence["sku"] = {
            "attribute_and_url": "sku_attribute",
            "url_parameter": "page_url",
            "craigslist_post_url": "page_url",
            "ebay_item_url": "page_url",
            "amazon_asin_url": "page_url",
        }.get(visible.get("sku_basis"), "visible")
    if record_id:
        observations["product_id"] = dict.fromkeys(
            ("open_graph", "product_container", "alternate_json"), record_id
        )
    linked_price = visible.get("price_basis") == "linked_offer"
    if (linked_price or not visible.get("price")) and not any(
        fields.get("price") or fields.get("price_currency") for fields in (ld, micro, meta, detail)
    ):
        if cart := buybox_price(scope, visible.get("sku")):
            visible.update(cart)
            if linked_price:
                result["price"] = cart["price"]
                visible["price_basis"] = "featured_offer"
            observations["price"] = {"cart_form": cart["price"]}
        elif not linked_price and (panel := panel_price(soup, url, visible.get("sku"), evidence=evidence)):
            visible.update(panel, price_basis="primary_price_panels")
            observations["sku"] = {"canonical": visible["sku"], "price_panel": visible["sku"]}
    for source, fields in (
        ("json_ld", ld),
        ("microdata", micro),
        ("open_graph", meta),
        ("visible", visible),
        ("inventory", inventory),
        ("product_event", detail),
    ):
        if (
            source == "product_event"
            and result.get("sku")
            and fields.get("sku")
            and fields["sku"] != result["sku"]
        ):
            continue
        for key, value in fields.items():
            if (
                source == "visible"
                and key == "price_currency"
                and result.get("price")
                and Decimal(fields["price"]) != Decimal(result["price"])
            ):
                continue
            if value and key in ("price", "availability", "sku", "price_currency"):
                origin = evidence["sku"] if source == "visible" and key == "sku" else source
                observations.setdefault(key, {})[origin] = value
            if value and key not in result:
                result[key] = value
                evidence[key] = source
            elif value and key in ("price", "availability", "sku", "price_currency"):
                if key == "price":
                    agrees = Decimal(value) == Decimal(result[key])
                elif key == "sku":
                    agrees = value == result[key]
                else:
                    agrees = value.casefold() == result[key].casefold()
                if not agrees and key not in evidence.get("conflicts", []):
                    evidence.setdefault("conflicts", []).append(key)
    if (
        extra.get("availability_basis") == "explicit_unavailable"
        and result.get("price")
        and Decimal(result["price"]) == 0
        and not visible.get("price")
    ):
        result.pop("price")
        evidence.pop("price", None)
        evidence["placeholder_price"] = True
    # Confirm the item's identifier before excluding any stale list price.
    # The identity check uses the presence of an offer as a context signal.
    complete_offer_identity(scope, url, result, evidence, observations)
    if result.get("availability") in ("OutOfStock", "Discontinued") and _has_discontinued_notice(
        scope, observations.get("sku", {}).get(evidence.get("price")) or result.get("sku")
    ):
        # Keep the merchant's stock code intact. End of sale is a separate, visible fact.
        result["sale_status"] = "Discontinued"
        evidence["sale_status"] = "visible"
        observations["sale_status"] = {"visible": "Discontinued"}
        if result.get("price"):
            result.pop("price")
            evidence.pop("price", None)
            evidence["price_excluded"] = "discontinued"
    if (
        "sku" not in result
        and "price" not in result
        and not evidence.get("placeholder_price")
        and not evidence.get("price_excluded")
    ):
        return
    if "price" not in result:
        result.pop("price_currency", None)
        evidence.pop("price_currency", None)
    if result.get("sku") and result.get("price") and not result.get("price_currency"):
        if unit := item_currency(index, result["sku"], result["price"]):
            result["price_currency"] = unit
            evidence["price_currency"] = "item_event"
            observations["price_currency"] = {"item_event": unit}
    if "price_currency" in result:
        result["price_currency"] = result["price_currency"].upper()
    if "price_currency" in result and not _CURRENCY.fullmatch(result["price_currency"]):
        result.pop("price_currency")
        evidence.pop("price_currency")
    if (
        not ld
        and not detail
        and not any(micro.values())
        and not meta["price"]
        and not (visible.get("sku") or visible.get("price") and visible.get("availability"))
    ):
        return
    reconcile_offer_status(scope, result, evidence, observations)
    # A starting amount across other sellers is not a featured price or proof of stock.
    if not result.get("price") and result.get("sku"):
        for key, value in marketplace_minimum(soup, url, result["sku"]).items():
            result[key] = value
            evidence[key] = "variant_state"
            observations[key] = {"variant_state": value}
    _check_visible_values(scope, result, observations, variant=evidence.get("variant_price", {}).get("id"))
    note_gtin_evidence(scope, result, evidence, observations, page.sections.get("json_ld", []))
    if result.get("sku_basis") in ("amazon_asin_url", "amazon_asin_label") and "sku" not in evidence.get(
        "conflicts", ()
    ):
        sku = result["sku"]
        sources = observations["sku"]
        sources["page_url"] = sku
        # Resolve against the origin so an empty canonical cannot confirm the request path.
        origin = urljoin(url, "/")
        if selected_asin(scope, origin, landing=None) == sku:
            sources.update(title_attribute=sku, canonical=sku, cart_form=sku)
        if any(source != "page_url" and value == sku for source, value in sources.items()):
            result["sku_basis"] = "amazon_asin_confirmed"
    for field in ("price", "availability", "sku"):
        if result.get(field + "_basis"):
            evidence.setdefault("basis", {})[field] = result.pop(field + "_basis")
            evidence.pop(field + "_basis", None)
    # A path required to select an attribute is not a second, independent observation.
    if (
        result.get("sku")
        and len(result["sku"]) >= 5
        and evidence.get("sku") not in ("visible", "sku_attribute", "page_url")
    ):
        path = urlsplit(url).path
        if re.search(r"(?<![\w])" + re.escape(result["sku"]) + r"(?![\w])", path):
            observations.setdefault("sku", {})["page_url"] = result["sku"]
    page.sections["product_details"] = [result]
    evidence["observations"] = observations
    associate_minimum(scope, url, page.sections.get("json_ld", []), result, evidence)
    page.sections["product_evidence"] = [evidence]


_PRICE_TEXT = re.compile(
    r"(?:[$£¥€₹₽₩]|(?:EUR|USD|CAD|AUD|GBP|JPY|Rs\.?|R\$))\s*\d|\d\s*(?:[$£¥€₹₽₩]|EUR|USD|CAD|AUD|GBP|JPY|тг\.|元)",
    re.I,
)
_PRICE_UNIT = re.compile(r"€|£|₹|₽|₩|EUR|USD|CAD|AUD|GBP|JPY|тг\.|R\$", re.I)
_UNIT_CODES = {"€": "EUR", "£": "GBP", "₹": "INR", "₽": "RUB", "₩": "KRW", "ТГ.": "KZT", "R$": "BRL"}
_STOCK_TEXT = re.compile(
    r"^(?:currently )?(?:in stock(?: online)?|available|out of stock|sold out|currently unavailable|auf lager|en stock|disponibile)[.!]?$",
    re.I,
)


def _display_currency(labels, price):
    codes = set()
    for label in labels:
        if _amount(label) != price:
            continue
        units = _PRICE_UNIT.findall(label)
        if len(units) != 1:
            return ""
        unit = units[0].upper()
        currency = _UNIT_CODES.get(unit, unit)
        if not _offer_price(label, currency, {Decimal(price)}):
            return ""
        codes.add(currency)
    return _one(codes)


def _check_visible_values(scope, row, observations, *, variant=None):
    """Check a second representation. Never infer a new number by matching arbitrary body text."""
    wanted = {
        field
        for field in ("price", "sku", "availability")
        if row.get(field) and "visible" not in observations.get(field, {})
    }
    if not wanted:
        return
    sku = row.get("sku", "")
    for text in scope.find_all(string=True, limit=15000):
        if not wanted:
            return
        if (
            type(text) is not NavigableString
            or len(text) > 160
            or text.parent.name in ("script", "style", "template", "noscript", "title")
        ):
            continue
        line = _text(str(text))
        if not line:
            continue
        confirm = set()
        if (
            "price" in wanted
            and _PRICE_TEXT.search(line)
            and owns_label(text.parent, sku or None, variant=variant)
        ):
            amount = _amount(line)
            units = {_UNIT_CODES.get(unit.upper(), unit.upper()) for unit in _PRICE_UNIT.findall(line)}
            same_unit = not units or not row.get("price_currency") or units == {row["price_currency"]}
            if same_unit and amount and Decimal(amount) == Decimal(row["price"]):
                confirm.add("price")
            elif row.get("price_basis") == "displayed_offer" and _offer_price(
                line, row.get("price_currency"), {Decimal(row["price"])}
            ):
                confirm.add("price")
        raw_line = str(text).strip()
        if "sku" in wanted and len(sku) >= 4 and sku in raw_line:
            if (
                raw_line == sku or (_SKU_LABEL.fullmatch(raw_line) and raw_line.endswith(sku))
            ) and _primary_identifier(text.parent):
                confirm.add("sku")
        if "availability" in wanted and _STOCK_TEXT.fullmatch(line):
            key = line.rstrip(".!").casefold()
            if "out of stock" in key or key in ("sold out", "currently unavailable"):
                status = "OutOfStock"
            else:
                status = "InStock"
            if status == row["availability"]:
                confirm.add("availability")
        if not confirm or not _displayed(text.parent):
            continue
        if any(
            node.name in ("aside", "nav", "del", "s", "footer", "head")
            or _UNRELATED.search(" ".join(node.get("class", [])) + " " + (node.get("id") or ""))
            for node in text.parents
        ):
            continue
        if text.parent.has_attr("itemprop") and not text.parent.has_attr("content"):
            continue
        for field in confirm:
            observations.setdefault(field, {})["visible_text"] = row[field]
            wanted.remove(field)
