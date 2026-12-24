"""Compare independently supplied references with an immutable captured offer."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .keychain_results import load_index, run_path
from .offer_scope import OFFER_EVIDENCE_VERSION, offer_scope
from .page_products import _stock
from .product_gtin import check_gtin, same_gtin, valid_gtin
from .page_replay import _load, _section, batch_sources, read_snapshot
from .product_review import _identity_issue
from .page_sniper import populated


class OfferReference(BaseModel):
    """One independently reviewed product and variant at the time of capture."""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    run_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    snapshot_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    source: Literal["merchant_feed", "reviewer", "blind_review"]
    judgment: Literal["same", "different", "redirect", "non_product", "uncertain"]
    sku: str | None = Field(default=None, min_length=1, max_length=256)
    asin: str | None = Field(default=None, pattern=r"^[A-Z0-9]{10}$")
    gtin: str | None = None
    price: str | None = Field(default=None, pattern=r"^[0-9]{1,18}(\.[0-9]{1,6})?$")
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    availability: str | None = Field(default=None, min_length=1, max_length=64)

    @field_validator("gtin", mode="before")
    @classmethod
    def _check_gtin(cls, value):
        if value is not None and not valid_gtin(value):
            raise ValueError("Use a complete GTIN string with a valid check digit")
        return value


def _display(value):
    return str(value).strip() if value is not None else ""


def _price(value):
    try:
        amount = Decimal(_display(value))
        return amount if amount.is_finite() and amount >= 0 else None
    except InvalidOperation:
        return None


def _availability(value: str | None) -> str:
    if not value:
        return ""
    if "/" in value:
        term = re.fullmatch(r"https?://schema\.org/([a-z]+)/?", value, re.IGNORECASE)
        if not term:
            return ""
        value = term[1]
    return _stock(value)


def _compare(observed, expected):
    if expected in ("", None):
        return "unknown"
    if observed in ("", None):
        return "missing"
    return "match" if observed == expected else "mismatch"


def review_offer(run_id: str, reference: OfferReference | None = None) -> dict:
    path = run_path(run_id)
    index = load_index(path)
    return _review_capture(path, index, reference)


def _review_capture(path, index, reference):
    run_id = path.name
    receipt = index.get("replay", {})
    if receipt.get("status") != "saved":
        raise ValueError("Product review requires a captured single HTML page")
    snapshot, page = read_snapshot(path, index)
    digest = receipt["snapshot_sha256"]
    if reference is None:
        # Send only the identity task to the reviewer, never the predictions or saved HTML.
        url = snapshot["requested_url"]
        return {
            "data": dict(
                run_id=run_id,
                snapshot_sha256=digest,
                url_sha256=sha256(url.encode()).hexdigest(),
                requested=url,
                observed=page["url"],
                page_title=page["title"] or "(no title recorded)",
            )
        }
    if reference.run_id != run_id or reference.snapshot_sha256 != digest:
        raise ValueError("Review does not refer to the selected run and snapshot")
    rows = _section(path, index, "records")
    held = _section(path, index, "review_records")
    if rows and held:
        raise ValueError("Ambiguous review sections")
    candidates = rows or held
    projection = index.get("sniper", {})
    decision = projection.get("product_review")
    report = dict(
        run_id=run_id,
        snapshot_sha256=digest,
        source=reference.source,
        judgment=reference.judgment,
        released=len(rows),
        held=len(held),
        requests=0,
        decision=decision,
    )
    if reference.judgment != "same":
        verdict = "unknown" if reference.judgment == "uncertain" else ("wrong_item" if rows else "withheld")
        return dict(report, status=verdict)
    if (
        len(candidates) != 1
        or not isinstance(candidates[0], dict)
        or projection.get("selected_source") != "product_details"
    ):
        return dict(report, status="unknown", reason="no_unique_product")
    row = candidates[0]
    details = _section(path, index, "product_details")
    if len(details) != 1:
        return dict(report, status="unknown", reason="no_unique_product")
    pointers = projection.get("field_pointers", {})
    projected = {pointer: row[target] for target, pointer in pointers.items() if populated(row.get(target))}
    # A numeric projection can erase leading zeros. Only verify an identifier that was actually returned.
    raw_sku = details[0].get("sku") if "/sku" in projected else None
    sku = _compare(raw_sku if isinstance(raw_sku, str) and populated(raw_sku) else None, reference.sku)
    stock = _compare(_availability(projected.get("/availability")), _availability(reference.availability))
    currency = _display(details[0].get("price_currency")).upper()
    price = _compare(_price(projected.get("/price")), _price(reference.price))
    if reference.price and price not in ("unknown", "missing"):
        if not reference.currency or not currency:
            price = "unknown"
        elif currency != reference.currency:
            price = "currency_mismatch"
    # The projection can omit a disputed unit even when the amount itself is unanimous.
    evidence = _section(path, index, "product_evidence")
    conflicts = {"/" + field for fact in evidence for field in fact.get("conflicts", ())}
    conflicts.update(pointers[key] for key in projection.get("conflicting_fields", ()) if key in pointers)
    if conflicts.intersection(("/price", "/price_currency")):
        price = "unknown"
    if "/availability" in conflicts:
        stock = "unknown"
    if "/sku" in conflicts or projection.get("identity_issue"):
        sku = "unknown"
    fact = evidence[0] if len(evidence) == 1 else {}
    scope = offer_scope(fact, details[0], page["url"])
    if reference.source == "merchant_feed" and (
        "offer_scope" not in projection or projection.get("offer_evidence_version") != OFFER_EVIDENCE_VERSION
    ):
        # Re-evaluate older snapshots without modifying the original record.
        replay = _load(path, index)
        original = replay.sections
        expected = getattr(replay.plan, "expected_gtin", "")
        if expected and check_gtin(original, expected) != "verified":
            sku = "unknown"
        fresh = original.get("product_details", [])
        facts = original.get("product_evidence", [])
        if len(fresh) != 1 or len(facts) != 1:
            sku = "unknown"
        else:
            selected, selection = fresh[0], facts[0]
            scope = offer_scope(selection, selected, page["url"])
            disputed = selection.get("conflicts", ())
            issue = _identity_issue(
                snapshot["requested_url"], page["url"], selection, selected, check_picker=True
            )
            if issue or selection.get("error_document") or selected.get("sku") != raw_sku:
                sku = "unknown"
            if (
                _price(selected.get("price")) != _price(projected.get("/price"))
                or _display(selected.get("price_currency")).upper() != currency
                or "price" in disputed
                or "price_currency" in disputed
            ):
                price = "unknown"
            if (
                _availability(selected.get("availability")) != _availability(projected.get("/availability"))
                or "availability" in disputed
            ):
                stock = "unknown"
    report["offer_scope"] = scope
    uncertain = "/sku" in conflicts or bool(projection.get("identity_issue"))
    codes = {}
    if reference.gtin:
        gtin = fact.get("gtin")
        if uncertain or fact.get("gtin_conflict") or not valid_gtin(gtin):
            codes["gtin"] = "unknown"
        else:
            codes["gtin"] = "match" if same_gtin(gtin, reference.gtin) else "mismatch"
    if reference.asin:
        confirmed = fact.get("basis", {}).get("sku") == "amazon_asin_confirmed"
        codes["asin"] = _compare(raw_sku, reference.asin) if confirmed and not uncertain else "unknown"
    if reference.sku and scope["identifier"] != "page_code" and sku != "missing":
        sku = "unknown"
        report["comparison_limit"] = "seller_sku_unverified"
    if any(state != "match" for state in codes.values()):
        price = stock = "unknown"
        report["comparison_limit"] = "identifier_not_confirmed"
    # A catalog match cannot bind an amount to a specific merchant.
    if reference.source == "merchant_feed":
        if sku != "match":
            price = stock = "unknown"
        elif scope["price"] in ("merchant_minimum", "starting_price", "multiple_offers"):
            price = stock = "unknown"
            report["comparison_limit"] = "offer_not_selected"
    fields = {"price": price, "sku": sku, "availability": stock, **codes}
    # A reviewer can explicitly request a catalog comparison without making a seller SKU claim.
    checks = fields.copy()
    if reference.sku is None and codes and reference.source != "merchant_feed":
        del checks["sku"]
    if any(value in ("mismatch", "currency_mismatch") for value in checks.values()):
        status = "mismatch"
    elif "missing" in checks.values():
        status = "incomplete"
    elif "unknown" in checks.values() or conflicts or decision in ("conflicting_fields", "different_item"):
        status = "unknown"
    else:
        status = "match"
    return dict(report, status=status, fields=fields)


def review_batch(run_id: str, references: list[OfferReference]) -> dict:
    """Compare a feed with immutable batch captures, including every unavailable source."""
    if not 1 <= len(references) <= 25:
        raise ValueError("Supply 1–25 product references")
    by_id = {ref.run_id: ref for ref in references}
    if len(by_id) != len(references):
        raise ValueError("Duplicate product reference")
    path = run_path(run_id)
    sources, captures = batch_sources(path, load_index(path))
    if by_id.keys() - captures.keys():
        raise ValueError("Each reference requires a captured child of this batch")
    results = []
    for offset, source in enumerate(sources):
        child = source.get("run_id")
        if source.get("replay", {}).get("status") != "saved":
            item = dict(status="unavailable", run_id=child)
        elif child not in by_id:
            item = dict(status="unreviewed", run_id=child)
        else:
            item = _review_capture(run_path(child), captures[child], by_id[child])
        results.append({"offset": offset, **item})
    counts = Counter(r["status"] for r in results)
    status = "partial"
    if counts["mismatch"] or counts["wrong_item"]:
        status = "mismatch"
    elif counts["match"] == len(results) and all(row["released"] == 1 for row in results):
        status = "match"
    return dict(run_id=run_id, requests=0, status=status, counts=dict(counts), sources=results)
