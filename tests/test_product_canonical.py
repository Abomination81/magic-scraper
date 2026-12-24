"""Only publisher declarations tied to the current item can be suggested."""

import json

import pytest

from magic_scraper.product_canonical import CanonicalSuggestion, suggest_product_canonicals


BASE = "https://shop.test"
SHORT = BASE + "/dp/X123456789"
LONG = BASE + "/Blue-Linen-Cushion/dp/X123456789"
DETAILS = """
    <input name="ASIN" value="X123456789">
    <table><tr><th>ASIN</th><td>X123456789</td></tr></table>
"""


def canonical(url):
    return f'<link rel="canonical" href="{url}">'


def product(body, pid=""):
    return f'<div itemtype="https://schema.org/Product" data-pid="{pid}">{body}</div>'


def test_declaration_requires_selected_and_displayed_id():
    markup = canonical(LONG) + DETAILS
    assert suggest_product_canonicals(SHORT, markup) == (
        CanonicalSuggestion(LONG, "link[rel=canonical]", "X123456789"),
    )
    assert not suggest_product_canonicals(SHORT, canonical(LONG))
    assert not suggest_product_canonicals(SHORT, markup.replace(">X123456789<", ">X123456788<"))
    assert not suggest_product_canonicals(SHORT, markup.replace('value="X123456789"', 'value="X123456788"'))


@pytest.mark.parametrize(
    "other",
    [
        LONG.replace("shop.test", "shop.fr"),
        LONG.replace("shop.test", "seller.shop.test"),
        LONG.replace("shop.test", "seller@shop.test"),
        LONG.replace("https:", "http:"),
        LONG.replace("Blue", "en-us/Blue"),
        LONG.replace("Blue", "fr%2FBlue"),
        LONG.replace("Blue", "../Blue"),
        LONG.replace("789", "780"),
        LONG + "?seller=other",
        LONG + "#variant",
        "//shop.test/Blue-Linen-Cushion/dp/X123456789",
        "https://[broken",
        "javascript:void(0)",
    ],
)
def test_rejects_changed_item_origin_locale_or_ambiguous_url(other):
    assert not suggest_product_canonicals(SHORT, canonical(other) + DETAILS)


@pytest.mark.parametrize(
    "tags",
    [
        '<a href="' + LONG + '">related</a>',
        '<link rel="alternate" href="' + LONG + '">',
        '<link rel="canonical" hreflang="es" href="' + LONG + '">',
        '<base href="https://other.test/">' + canonical(LONG),
        canonical(LONG) + canonical(SHORT),
        canonical(LONG) + '<meta property="og:url" content="' + SHORT + '">',
        "<template>" + canonical(LONG) + "</template>",
    ],
)
def test_rejects_unrelated_or_conflicting_declarations(tags):
    assert not suggest_product_canonicals(SHORT, tags + DETAILS)


def test_listing_requires_both_declarations_and_same_scoped_sku():
    original = BASE + "/local/old-chair_123456"
    declared = BASE + "/local/old-wood-chair_123456"
    data = product('<span itemprop="sku">123456</span>')
    tags = canonical(declared) + f'<meta property="og:url" content="{declared}">'
    (suggestion,) = suggest_product_canonicals(original, tags + data)
    assert suggestion.url == declared
    assert not suggest_product_canonicals(original, canonical(declared) + data)
    assert not suggest_product_canonicals(original, tags + data.replace("123456", "987654"))
    assert not suggest_product_canonicals(original, tags.replace("/local/", "/other/") + data)
    assert not suggest_product_canonicals(original, tags + data + data)


def test_only_remove_navigation_parameters_from_verified_product():
    url = BASE + "/stock/123456.htm"
    markup = canonical("/stock/123456.htm") + product("Item #123456")
    tracking = "?utm_source=feed&utm_medium=referral&cid=referral:feed"
    (suggestion,) = suggest_product_canonicals(url + tracking, markup)
    assert suggestion.url == url
    for tail in ("", "#start=3", "?cid=other", "?lang=fr", "?seller=A", "?variant=B", "#sku=123"):
        assert not suggest_product_canonicals(url + tail, markup)


def test_selected_sku_must_match_product_and_only_offer_with_original_encoding_preserved():
    url = BASE + "/desk-X1234.html"
    original = url + "?cgid=furniture#start=5"
    selected = BASE + "/desk-X1234%2D2.html"
    markup = canonical(url) + product("SKU X1234", "X1234-2")
    offer = {"@type": "Offer", "url": selected}
    data = {"@type": "Product", "sku": "X1234-2", "productID": "X1234-2", "url": selected, "offers": [offer]}

    def suggest(**updates):
        script = '<script type="application/ld+json">' + json.dumps(data | updates) + "</script>"
        return suggest_product_canonicals(original, markup + script)

    parent, child = suggest()
    assert parent.url == url
    assert child == CanonicalSuggestion(selected, "Product.url + Offer.url", "X1234-2")
    assert suggest(sku="X1234-3") == (parent,)
    assert suggest(offers=[offer, offer]) == (parent,)
    assert suggest(offers={**offer, "url": url}) == (parent,)
    for other in (
        selected.replace("shop.test", "shop.de"),
        selected.replace("/desk", "/fr/desk"),
        selected.replace("D2", "D3"),
    ):
        assert suggest(url=other, offers={**offer, "url": other}) == (parent,)
