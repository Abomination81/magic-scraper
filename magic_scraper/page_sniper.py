"""Schema-targeted sniper extraction, value normalization, and extraction quality scoring."""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass, field
from datetime import datetime
import html
import math
import re
from typing import Any

from .offer_scope import OFFER_EVIDENCE_VERSION, offer_scope
from .recipes import escape
from .urls import safe_value

ALLOWED_TYPES = frozenset(
    {"any", "text", "currency", "number", "percent", "date", "email", "phone", "url", "link", "bool"}
)

_SYNONYM_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"price", "cost", "amount", "msrp"}),
    frozenset({"name", "title", "company", "entity", "organization", "org", "brand", "label", "product"}),
    frozenset({"url", "link", "href", "website", "uri", "homepage", "permalink"}),
    frozenset({"date", "posted", "published", "created", "updated", "timestamp", "time", "day"}),
    frozenset({"location", "address", "place"}),
    frozenset({"email", "mail", "contact_email"}),
    frozenset({"phone", "tel", "telephone", "mobile"}),
    frozenset({"rating", "score", "stars", "rank", "points"}),
    frozenset({"id", "sku", "code", "slug", "identifier", "key"}),
    frozenset({"description", "summary", "bio", "body", "excerpt", "details"}),
)

_SYNONYM_MAP: dict[str, frozenset[str]] = {word: group for group in _SYNONYM_GROUPS for word in group}

_CURRENCY_SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY"}
_CURRENCY_RE = re.compile(
    r"^\s*(?P<pre>USD|EUR|GBP|CAD|AUD|JPY|[$€£¥])?\s*(?P<num>-?\d{1,3}(?:,\d{3})*(?:\.\d+)?|-?\d+(?:\.\d+)?)\s*(?P<post>USD|EUR|GBP|CAD|AUD|JPY)?\s*$",
    re.I,
)
_NUMBER_RE = re.compile(r"^\s*-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*$")
_PERCENT_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*%\s*$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE_RE = re.compile(r"^\+?[\d\s().-]{7,20}$")
_URL_RE = re.compile(r"^https?://\S+$", re.I)
_ISO_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:[T\s].*)?$")
_DATE_FORMATS = ("%Y/%m/%d", "%m/%d/%Y", "%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y")

_SOURCE_TIER_RANK = {
    "api_json": 5,
    "hydration_state": 4,
    "structured_file": 4,
    "table": 3,
    "heuristic_dom": 2,
    "text_only": 1,
}


def source_tier(method: str, kind: str) -> str:
    if method == "product_details":
        return "product_markup"
    if method in ("browser_json", "json_object", "geojson_feature", "filing_columns") or method.startswith(
        "json_pointer:"
    ):
        return "api_json"
    if method in ("embedded_json", "json_ld"):
        return "hydration_state"
    if kind in ("parquet", "xlsx", "csv", "tsv", "jsonl", "pdf"):
        return "structured_file"
    if method in ("table", "worksheet_headers", "pdf_tables", "fixed_width", "registry_details"):
        return "table"
    if method in ("repeated_elements", "story_rows", "css", "xml_entries", "xml_attributes"):
        return "heuristic_dom"
    return "text_only"


def _section_tier(name: str, default_tier: str) -> str:
    if name == "product_details":
        return "product_markup"
    if name.startswith("response_") or name == "network_records":
        return "api_json"
    if name in ("embedded_records", "json_ld"):
        return "hydration_state"
    if name.startswith(("table_", "sheet_")):
        return "table"
    if name == "dom_records":
        return "heuristic_dom"
    return default_tier


def _tokens(label: str) -> list[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", label)
    return [tok for tok in re.split(r"[^a-z0-9]+", spaced.lower()) if tok]


def _infer_type(field_name: str) -> str:
    toks = set(_tokens(field_name))
    if "currency" in toks and "amount" not in toks:
        return "any"
    if toks & {"price", "cost", "amount", "salary", "revenue", "fee", "msrp"}:
        return "currency"
    if toks & {"url", "link", "href", "website", "uri"}:
        return "url"
    if toks & {"email", "mail"}:
        return "email"
    if toks & {"phone", "tel", "telephone", "mobile"}:
        return "phone"
    if toks & {"date", "posted", "published", "created", "updated"}:
        return "date"
    if toks & {"percent", "pct", "margin"}:
        return "percent"
    return "any"


def parse_want_schema(want: dict[str, str] | list[str] | None) -> dict[str, str]:
    if not want:
        return {}
    if isinstance(want, list):
        if len(want) > 40 or any(not isinstance(k, str) or not (1 <= len(k.strip()) <= 100) for k in want):
            raise ValueError("want must contain 1–40 field names of 1–100 characters")
        return {k.strip(): _infer_type(k.strip()) for k in want}
    if not isinstance(want, dict) or len(want) > 40:
        raise ValueError("want must be a list of field names or a mapping of up to 40 fields")
    normalized: dict[str, str] = {}
    for key, kind in want.items():
        if not isinstance(key, str) or not (1 <= len(key.strip()) <= 100):
            raise ValueError("want field names must be 1–100 characters")
        kind_norm = (kind or "any").strip().lower()
        if kind_norm not in ALLOWED_TYPES:
            raise ValueError(f"Unsupported want field type: {kind}")
        normalized[key.strip()] = "url" if kind_norm == "link" else kind_norm
    return normalized


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(value)).strip()


def _parse_currency(value: Any) -> tuple[float | None, str]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value), ""
    if not isinstance(value, str):
        return None, ""
    cleaned = _clean_text(value)
    match = _CURRENCY_RE.match(cleaned)
    if not match:
        return None, ""
    pre = (match.group("pre") or "").strip()
    post = (match.group("post") or "").strip()
    if not pre and not post:
        return None, ""
    code = _CURRENCY_SYMBOLS.get(pre, pre.upper() or post.upper())
    amount = float(match.group("num").replace(",", ""))
    return (amount, code) if math.isfinite(amount) else (None, "")


def _parse_date(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = _clean_text(value)
    iso = _ISO_DATE_RE.match(cleaned)
    if iso:
        try:
            return datetime.fromisoformat(cleaned).date().isoformat()
        except ValueError:
            return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _matches_type(value: Any, kind: str) -> bool:
    if value is None or value == "":
        return False
    if kind in ("any", "text"):
        return isinstance(value, (str, int, float, bool)) and bool(str(value).strip())
    if kind == "bool":
        return isinstance(value, bool) or str(value).strip().lower() in ("true", "false", "yes", "no")
    if kind == "currency":
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return True
        amt, _ = _parse_currency(value)
        return amt is not None or bool(
            _NUMBER_RE.fullmatch(value.strip()) if isinstance(value, str) else False
        )
    if kind == "number":
        return (isinstance(value, (int, float)) and not isinstance(value, bool)) or (
            isinstance(value, str) and bool(_NUMBER_RE.match(value))
        )
    if kind == "percent":
        return isinstance(value, str) and bool(_PERCENT_RE.match(value))
    if kind == "date":
        return _parse_date(value) is not None
    if kind == "email":
        return isinstance(value, str) and bool(_EMAIL_RE.match(value.strip()))
    if kind == "phone":
        return (
            isinstance(value, str)
            and bool(_PHONE_RE.match(value.strip()))
            and sum(c.isdigit() for c in value) >= 7
        )
    if kind == "url":
        return isinstance(value, str) and bool(_URL_RE.match(value.strip()))
    return False


def _normalize_value(value: Any, kind: str = "any") -> tuple[Any, str]:
    if value is None:
        return None, ""
    if isinstance(value, str):
        cleaned = _clean_text(value)
        if kind == "currency":
            amt, code = _parse_currency(cleaned)
            if amt is not None:
                return amt, code
        elif kind == "percent":
            m = _PERCENT_RE.match(cleaned)
            if m:
                percent = float(m.group(1))
                return (percent, "") if math.isfinite(percent) else (cleaned, "")
        elif kind == "number":
            if _NUMBER_RE.match(cleaned):
                digits = cleaned.replace(",", "")
                if "." not in digits:
                    try:
                        return int(digits), ""
                    except ValueError:
                        return cleaned, ""
                num = float(digits)
                return (num, "") if math.isfinite(num) else (cleaned, "")
        elif kind == "date":
            iso = _parse_date(cleaned)
            if iso:
                return iso, ""
        elif kind == "bool":
            low = cleaned.lower()
            if low in ("true", "yes"):
                return True, ""
            if low in ("false", "no"):
                return False, ""
        elif kind == "any":
            amt, code = _parse_currency(cleaned)
            if amt is not None and code:
                return amt, code
        return cleaned, ""
    return value, ""


def normalize_records(
    rows: list[dict[str, Any]], schema: dict[str, str] | None = None
) -> list[dict[str, Any]]:
    normalized = []
    for row in rows:
        if not isinstance(row, dict):
            normalized.append(row)
            continue
        out: dict[str, Any] = {}
        for key, value in row.items():
            kind = (schema or {}).get(key, "any")
            # An SKU can contain repeated spaces, literal entities or currency-like text.
            # Only an explicit conversion (such as number) should change its meaning.
            if (
                kind in ("text", "any")
                and isinstance(value, str)
                and isinstance(key, str)
                and key.removeprefix("/").casefold() == "sku"
            ):
                out[key] = value.strip()
            elif isinstance(value, dict):
                out[key] = {k: _normalize_value(v, "any")[0] for k, v in value.items()}
            elif isinstance(value, list):
                out[key] = [_normalize_value(v, "any")[0] for v in value]
            else:
                val, currency = _normalize_value(value, kind)
                out[key] = val
                if currency and f"{key}_currency" not in row:
                    out[f"{key}_currency"] = currency
        normalized.append(out)
    return normalized


def populated(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip()) and value != "[REDACTED]"
    if isinstance(value, (dict, list)):
        return bool(value)
    return value is not None


PathParts = tuple[str, ...]
MAX_COLUMNS = 2048
MAX_CANDIDATES = 5


def _paths(row: dict[str, Any], prefix: PathParts = ()):
    # Keep literal dots distinct from object boundaries, including in column names.
    for key, value in row.items():
        path = (*prefix, str(key))
        if isinstance(value, dict) and value and len(path) < 4:
            yield from _paths(value, path)
        else:
            yield path


def _pointer(path: PathParts) -> str:
    return "/" + "/".join(escape(part) for part in path)


def _read_path(row: Any, path: PathParts) -> Any:
    for key in path:
        if isinstance(row, list) and re.fullmatch(r"0|[1-9][0-9]{0,8}", key):
            if int(key) >= len(row):
                return None
            row = row[int(key)]
            continue
        if not isinstance(row, dict):
            return None
        row = safe_value(key, row.get(key))
        if row == "[REDACTED]":
            return None
    return row


def _name_score(target: str, path: PathParts) -> float:
    """Deterministic evidence weights. Never infer the meaning of a column from its type alone."""
    if target.startswith("/"):
        return float(target == _pointer(path))
    if path == (target,):
        return 1.0
    label = ".".join(path)
    if label == target:
        return 0.99
    requested = set(_tokens(target))
    tokens = set(_tokens(label))
    if not requested or not tokens:
        return 0.0
    if _tokens(target) == _tokens(label):
        return 0.96
    # A shipping fee is not an alternative price for a product.
    if requested == {"price"} and tokens & {
        "shipping",
        "delivery",
        "freight",
        "tax",
        "fee",
        "fees",
        "discount",
        "savings",
        "postage",
        "currency",
        "valid",
        "expires",
        "expiry",
        "history",
        "timestamp",
        "change",
        "percent",
        "percentage",
        "date",
    }:
        return 0.0
    if "." in target:
        return 0.0
    if target.casefold() == path[-1].casefold() or requested <= tokens:
        return 0.85
    if len(requested) == 1 and _SYNONYM_MAP.get(next(iter(requested)), frozenset()) & tokens:
        return 0.7
    return 0.0


@dataclass
class _Projection:
    paths: dict[str, PathParts] = field(default_factory=dict)
    confidence: dict[str, float] = field(default_factory=dict)
    ambiguous: dict[str, list[str]] = field(default_factory=dict)
    invalid: dict[str, int] = field(default_factory=dict)
    rows: list[dict[str, Any]] = field(default_factory=list)
    offsets: list[int] = field(default_factory=list)
    truncated: bool = False


def _project(rows: list, schema: dict[str, str], field_paths: dict[str, str] | None = None) -> _Projection:
    projection = _Projection(confidence=dict.fromkeys(schema, 0.0))
    columns: set[PathParts] = set()
    for row in rows:
        if isinstance(row, dict):
            for path in _paths(row):
                if len(columns) < MAX_COLUMNS or path == (path[0],) and path[0] in schema:
                    columns.add(path)
                elif path not in columns:
                    projection.truncated = True
    # Reserve exact names first. Never let request order decide which field owns a column.
    claims: dict[PathParts, list[tuple[float, str]]] = {}
    for target in schema:
        source = (field_paths or {}).get(target, target)
        if source.startswith("/"):
            path = tuple(x.replace("~1", "/").replace("~0", "~") for x in source[1:].split("/"))
            options = (
                [(1.0, path)]
                if path in columns or any(_read_path(row, path) is not None for row in rows)
                else []
            )
        elif (target,) in columns:
            options = [(1.0, (target,))]
        elif projection.truncated:
            options = []
        else:
            options = [(score, col) for col in columns if (score := _name_score(target, col))]
        if not options:
            continue
        best = max(score for score, _ in options)
        leaders = sorted(col for score, col in options if score == best)
        if len(leaders) != 1:
            projection.ambiguous[target] = [_pointer(col) for col in leaders[:MAX_CANDIDATES]]
            continue
        claims.setdefault(leaders[0], []).append((best, target))
    for path, contenders in claims.items():
        highest = max(score for score, _ in contenders)
        tied = sum(score == highest for score, _ in contenders) > 1
        for score, target in contenders:
            if score < highest or tied:
                projection.ambiguous[target] = [_pointer(path)]
            else:
                projection.paths[target] = path
                projection.confidence[target] = score

    populated_fields = set()
    for offset, row in enumerate(rows):
        output = {}
        for target, path in projection.paths.items():
            value = _read_path(row, path)
            kind = schema[target]
            if populated(value) and kind != "any" and not _matches_type(value, kind):
                projection.invalid[target] = projection.invalid.get(target, 0) + 1
                value = None
            output[target] = value
            if populated(value):
                populated_fields.add(target)
        if any(populated(value) for value in output.values()):
            projection.rows.append(output)
            projection.offsets.append(offset)
    # An empty column reserves its name, but provides no evidence of a value.
    for target in projection.paths.keys() - populated_fields:
        del projection.paths[target]
        projection.confidence[target] = 0.0
    return projection


def requests_offer_fields(want):
    """Use the same field matching for offer selection and identity review."""
    return any(
        _name_score(target, ("offers", field)) or _name_score(target, (field,))
        for target in want
        for field in (
            "sku",
            "price",
            "priceCurrency",
            "price_currency",
            "availability",
            "marketplace_minimum",
        )
    )


def apply_sniper_schema(
    sections: dict[str, list],
    want: dict[str, str],
    *,
    method: str,
    kind: str,
    normalize: bool = False,
    field_paths: dict[str, str] | None = None,
    verified_listing: bool = False,
) -> dict[str, Any]:
    """Select the best supported dataset and project requested fields with source evidence."""
    default_tier = source_tier(method, kind)
    excluded = {
        "pages",
        "network",
        "tables",
        "diagnostics",
        "pagination",
        "metadata",
        "apis",
        "embedded",
        "product_evidence",
    }
    product = sections.get("product_details")
    requested_fields = {"_".join(_tokens(target)) for target in want}
    if not field_paths and {"price", "sku", "availability"}.intersection(requested_fields):
        # The combined network section duplicates every response, including recommendations.
        for source in sections.get("network", []):
            if source.get("secondary_products"):
                excluded.update(("network_records", source["section"]))
    product_fields = {
        "sku",
        "price",
        "price_currency",
        "availability",
        "order_option",
        "sale_status",
        "delivery_restriction",
        "product_number",
        "product_id",
        "marketplace_minimum",
        "marketplace_currency",
        "marketplace_offer_count",
    }
    price_targets = {
        target for target in want if target.removeprefix("/").casefold() in _SYNONYM_MAP["price"]
    }
    # Automatic matching must not restore sibling data through case, synonyms or raw offer paths.
    unselected = (
        product
        and len(product) == 1
        and not field_paths
        and any(
            fact.get("price_excluded") == "unselected_offer" for fact in sections.get("product_evidence", ())
        )
        and requests_offer_fields(want)
    )
    prefer_product = (
        product
        and len(product) == 1
        and (unselected or product_fields.intersection(requested_fields) or price_targets)
    )
    rejected_price = (
        prefer_product
        and price_targets
        and any(
            evidence.get("placeholder_price") or evidence.get("price_excluded")
            for evidence in sections.get("product_evidence", [])
        )
    )
    best = _Projection(confidence=dict.fromkeys(want, 0.0))
    best_name = ""
    best_tier = default_tier
    best_rank = None
    ties = []
    for name, rows in sections.items():
        if verified_listing and name != "product_details":
            # Only this section passed the original listing's identity checks.
            continue
        if field_paths and name != "records":
            continue
        if (rejected_price or unselected) and not field_paths and name != "product_details":
            continue
        if (
            name in excluded
            or not rows
            or not isinstance(rows, list)
            or not any(isinstance(r, dict) for r in rows)
        ):
            continue
        if name == "product_details" and not prefer_product:
            continue
        tier = _section_tier(name, default_tier)
        paths = field_paths
        if name == "product_details" and "product_id" in rows[0] and "sku" not in rows[0]:
            # A separately identified internal record ID cannot supply a missing seller SKU.
            paths = {"sku": "/sku"}
        if rejected_price and name == "product_details":
            # Exclusion applies before fuzzy projection. A range maximum cannot fill a missing price.
            paths = {**(paths or {}), **dict.fromkeys(price_targets, "/price")}
        candidate = _project(rows, want, paths)
        # Unrelated navigation is not a set of rejected product rows.
        if name in ("links", "images", "downloads") and not candidate.paths and not candidate.rows:
            continue
        rank = (
            bool(candidate.rows),
            len(candidate.paths),
            name == "product_details",
            round(sum(candidate.confidence.values()), 4),
            not candidate.ambiguous,
            _SOURCE_TIER_RANK.get(tier, 1),
            len(candidate.rows),
            name == "records",
        )
        if best_rank is None or rank > best_rank:
            best, best_name, best_rank, best_tier = candidate, name, rank, tier
            ties = []
        elif rank == best_rank and candidate.rows != best.rows:
            ties.append(name)
    if ties:
        best = _Projection(confidence=dict.fromkeys(want, 0.0))
    best_map = {target: ".".join(path) for target, path in best.paths.items()}
    best_rows, best_offsets = best.rows, best.offsets
    # Type penalties can make inferred and exact paths round to the same confidence.
    inferred = [name for name, score in best.confidence.items() if 0 < score < 1]
    evidence = {
        "field_confidence": best.confidence,
        "field_pointers": {target: _pointer(path) for target, path in best.paths.items()},
    }
    if best_name == "product_details" and sections.get("product_evidence"):
        facts = sections["product_evidence"][0]
        if len(sections["product_evidence"]) == len(product) == 1:
            page_url = (sections.get("pages") or [{}])[0].get("url", "")
            evidence["offer_scope"] = offer_scope(facts, product[0], page_url)
            evidence["offer_evidence_version"] = OFFER_EVIDENCE_VERSION
        if facts.get("minimum_offer"):
            evidence["minimum_offer"] = facts["minimum_offer"]
        context = {
            key: product[0][key]
            for key in (
                "order_option",
                "sale_status",
                "delivery_restriction",
                "marketplace_minimum",
                "marketplace_currency",
                "marketplace_offer_count",
            )
            if key in product[0]
        }
        for key in ("requested_asin", "selected_asin", "price_excluded", "placeholder_price"):
            if key in facts:
                context[key] = facts[key]
        if facts.get("variant_price"):
            context["variant_price"] = facts["variant_price"]
        if facts.get("unconfirmed_panel"):
            context["price_excluded"] = "canonical_conflict"
        if context:
            evidence["offer_context"] = context
        evidence["field_sources"] = {
            target: facts[path[0]] for target, path in best.paths.items() if path[0] in facts
        }
        observations = sections["product_evidence"]
        basis = {
            target: fact["basis"][path[0]]
            for target, path in best.paths.items()
            for fact in observations
            if path[0] in fact.get("basis", {})
        }
        if basis:
            evidence["field_basis"] = basis
        evidence["source_counts"] = {
            target: min(len(fact.get("observations", {}).get(path[0], {})) for fact in observations)
            for target, path in best.paths.items()
        }
        uncertainty = {key for fact in observations for key in fact.get("conflicts", [])}
        if "price_currency" in uncertainty:
            uncertainty.add("price")
        if facts.get("requested_asin"):
            # A selection mismatch also affects fields added later, such as
            # other sellers' minimum prices, even when SKU wasn't requested.
            uncertainty.update(path[0] for path in best.paths.values())
        conflicts = [target for target, path in best.paths.items() if path[0] in uncertainty]
        if conflicts:
            evidence["conflicting_fields"] = conflicts
        for target, source in evidence["field_sources"].items():
            best.confidence[target] = min(
                best.confidence[target],
                0.4
                if target in conflicts
                else 0.75
                if source in ("visible", "sku_attribute", "page_url")
                else 0.95,
            )
    for target, count in best.invalid.items():
        best.confidence[target] = round(
            best.confidence[target] * (1 - count / max(1, len(sections[best_name]))), 3
        )
    if inferred:
        evidence["inferred_fields"] = inferred
    if best.ambiguous:
        evidence["ambiguous_fields"] = best.ambiguous
    if best.invalid:
        evidence["type_mismatches"] = best.invalid
    if best.truncated:
        evidence["columns_truncated"] = True
    if ties:
        evidence["ambiguous_sources"] = sorted([best_name, *ties])[:MAX_CANDIDATES]
    if not best_name:
        return dict(
            selected_source="",
            source_tier=default_tier,
            matched_fields=[],
            missing_fields=list(want),
            field_map={},
            completeness=0.0,
            **evidence,
        )

    final_rows = (
        normalize_records(best_rows, want)
        if (normalize or any(v != "any" for v in want.values()))
        else best_rows
    )
    if sections.get("records") and best_name != "raw_records":
        sections["raw_records"] = sections["records"]
    source = "raw_records" if best_name == "records" else best_name
    source_rows = len(sections[source])
    sections["records"] = final_rows
    filtered = source_rows != len(final_rows)
    if filtered:
        sections["record_offsets"] = best_offsets
    # Ranges originally described the unprojected primary dataset.
    for page in sections.get("pages", []):
        ranges = page["ranges"]
        if "records" in ranges:
            ranges["raw_records"] = ranges.pop("records")
        region = ranges.get(source)
        if not region:
            continue
        start = bisect_left(best_offsets, region["offset"])
        end = bisect_left(best_offsets, region["offset"] + region["rows"])
        if end > start:
            ranges["records"] = {"offset": start, "rows": end - start}
            if filtered:
                ranges["record_offsets"] = ranges["records"]

    filled = sum(1 for row in final_rows for field in want if populated(row.get(field)))
    completeness = round(filled / max(1, source_rows * len(want)), 3)
    return {
        **evidence,
        "selected_source": best_name if best_rows else "",
        "source_section": source,
        "source_rows": source_rows,
        "excluded_rows": source_rows - len(final_rows),
        "source_tier": best_tier,
        "matched_fields": list(best_map),
        "missing_fields": [f for f in want if f not in best_map],
        "field_map": best_map,
        "completeness": completeness,
    }


def quality_scorecard(
    method: str, kind: str, sections: dict[str, list], wanted=None, source_rows=None
) -> dict[str, Any]:
    """Count populated cells across every output row without constructing a dense table."""
    rows = sections.get("records") or []
    counts = dict.fromkeys(wanted or (), 0)
    truncated = False
    for row in rows:
        if not isinstance(row, dict):
            continue
        for key, value in row.items():
            if key not in counts:
                if wanted:
                    continue
                if len(counts) == 256:
                    truncated = True
                    continue
                counts[key] = 0
            if populated(safe_value(key, value)):
                counts[key] += 1
    checked = len(rows) if source_rows is None else source_rows
    if method == "css" and source_rows is None:
        checked += sum(page.get("empty_selector_rows", 0) for page in sections.get("pages", []))
    if counts:
        sections["field_stats"] = [
            {"field": key, "populated": count, "missing": checked - count, "rows": checked}
            for key, count in counts.items()
        ]
    return {
        "source_tier": source_tier(method, kind),
        "completeness": round(sum(counts.values()) / max(1, checked * len(counts)), 3),
        "rows": len(rows),
        "rows_checked": checked,
        "fields_checked": len(counts),
        "fields_truncated": truncated,
    }
