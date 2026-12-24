"""Keep ambiguous offers inspectable without treating them as confirmed product records."""

import re
from urllib.parse import parse_qsl, unquote_to_bytes, urlsplit

from .offer_identity import _ASIN_PATH
from .page_sniper import requests_offer_fields

_VARIANT_KEYS = frozenset(("variant", "variantid", "variationid", "childsku", "sku"))


def _variants(url):
    parts = urlsplit(url)
    found = {}
    for component in (parts.query, parts.fragment.partition("?")[-1]):
        for key, value in parse_qsl(component, keep_blank_values=True):
            if key.casefold() in _VARIANT_KEYS:
                found.setdefault(key.casefold(), set()).add(value)
    return found


def _path_selection_issue(original: str, final: str) -> str:
    """A stable family ID alone cannot verify a choice removed from /item/choice/id."""
    # Split before decoding. A literal slash separates choices, while %2F is
    # part of one choice. Compare bytes so malformed UTF-8 stays distinct.
    before = [unquote_to_bytes(s) for s in urlsplit(original).path.strip("/").split("/")]
    after = [unquote_to_bytes(s) for s in urlsplit(final).path.strip("/").split("/")]
    if (
        len(before) < 3
        or len(after) < 2
        or not before[-3]
        or not before[-2]
        or not re.fullmatch(rb"[a-zA-Z]?\d{4,}", before[-1])
        or before[-1] != after[-1]
    ):
        return ""
    # Category prefixes may change independently of the item and its choice.
    item, choice = before[-3:-1]
    if len(after) >= 3 and after[-3] == item:
        return "variant_changed" if after[-2] != choice else ""
    if item in after[:-1]:
        return "variant_unverified"
    return ""


def _identity_issue(original: str, final: str, facts: dict, product: dict, *, check_picker: bool) -> str:
    # A redirect can change the selected product before any page-level evidence is collected.
    requested = _ASIN_PATH.search(urlsplit(original).path)
    arrived = _ASIN_PATH.search(urlsplit(final).path)
    if requested and arrived and requested[1] != arrived[1]:
        return "redirected_item"
    if facts.get("unconfirmed_panel"):
        return "canonical_conflict"
    if facts.get("requested_asin"):
        if facts.get("selected_asin") and facts["selected_asin"] != facts["requested_asin"]:
            return "different_item"
        return "ambiguous_selection"
    if issue := _path_selection_issue(original, final):
        return issue
    before = _variants(original)
    after = _variants(final)
    # A redirect can introduce a variant. Its picker must agree with the landed offer too.
    for name, values in (after | before).items():
        if len(values) != 1 or "" in values:
            return "ambiguous_selection"
        if name not in after:
            return "variant_unverified"
        if values != after[name]:
            return "variant_changed"
        if name == "variant" and check_picker and (picked := facts.get("selected_variant_ids")):
            if len(picked) > 1 or len(facts.get("selected_variant_skus", ())) > 1:
                return "ambiguous_selection"
            if picked[0] not in values:
                return "variant_changed"
            if product.get("sku") and (selected := facts.get("selected_variant_skus")):
                if str(product["sku"]) != selected[0]:
                    return "sku_mismatch"
        if name in ("childsku", "sku"):
            if not product.get("sku"):
                return "variant_unverified"
            if str(product["sku"]) not in values:
                return "sku_mismatch"
    if "sku" in facts.get("conflicts", ()):
        return "ambiguous_identifier"
    return ""


def review_product(run, projection: dict) -> None:
    """Review automatic product projections. Explicit non-product selections keep their contract."""
    direct = projection.get("selected_source") == "product_details"
    rows = run.sections.get("records")
    if not rows:
        return
    facts = run.sections.get("product_evidence", ())
    products = run.sections.get("product_details", ())
    offer_fields = requests_offer_fields(run.plan.want_schema)
    if not direct and (
        len(run.pages) != 1
        or run.pages[0]["kind"] != "html"
        or (
            not facts
            and (
                run.plan.field_paths or run.plan.row or run.plan.fields or getattr(run.plan, "row_path", None)
            )
        )
        or not offer_fields
    ):
        return
    issue = ""
    single = facts[0] if len(facts) == 1 else {}
    if len(run.pages) == 1:
        issue = _identity_issue(
            run.plan.request.url,
            run.pages[0]["url"],
            single,
            products[0] if len(products) == 1 else {},
            check_picker=offer_fields and not run.plan.field_paths,
        )
    if direct and not issue and single.get("error_document"):
        issue = "error_document"
    if not direct and single.get("conflicts") and not run.plan.field_paths:
        # A raw projection can win on column count. The item's known conflicts still apply.
        conflicts = set(single["conflicts"])
        if "price_currency" in conflicts:
            conflicts.add("price")
        affected = [
            key
            for key, path in projection["field_map"].items()
            if path.split(".")[-1] in conflicts or key.removeprefix("/") in conflicts
        ]
        if affected:
            projection["conflicting_fields"] = affected
    if issue:
        projection["identity_issue"] = issue
    if issue in ("different_item", "redirected_item", "variant_changed", "sku_mismatch"):
        decision = "different_item"
    elif issue or projection.get("conflicting_fields"):
        decision = "conflicting_fields"
    elif not direct:
        return
    elif projection.get("missing_fields"):
        decision = "missing_fields"
    else:
        decision = "fields_present"
    projection["product_review"] = decision


def hold_records(sections: dict) -> None:
    if sections.get("records"):
        sections["review_records"] = sections.pop("records")
        for page in sections.get("pages", ()):
            ranges = page["ranges"]
            if "records" in ranges:
                ranges["review_records"] = ranges.pop("records")


def hold_product(summary: dict, sections: dict) -> None:
    decision = summary.get("sniper", {}).get("product_review")
    if decision not in ("different_item", "conflicting_fields") or not sections.get("records"):
        return
    summary["product_hold"] = {
        "reason": decision,
        "rows": len(sections["records"]),
        "section": "review_records",
    }
    summary["warnings"].append("product_review_required")
    if summary["status"] == "ok":
        summary["status"] = "partial"
    hold_records(sections)
