"""Check explicit item ownership on the DOM path providing a visible fact."""

from itertools import chain


def owns_label(node, sku, *, variant=None, descendants=False):
    """A label cannot describe another product or a narrower variant."""
    children = node.find_all(True) if descendants else ()
    for tag in chain((node,), node.parents, children):
        for key, value in tag.attrs.items():
            if not key.startswith("data-"):
                continue
            if key.endswith(("-sku", "-asin")) and sku is not None and str(value).strip() != str(sku):
                return False
            if key.endswith("-variant-id") and (variant is None or str(value) != str(variant)):
                return False
    return True
