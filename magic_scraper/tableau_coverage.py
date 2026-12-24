"""Pure metadata audit of Tableau field and selection coverage; no network or row merges."""
# ruff: noqa: TRY004 -- JSON metadata contract failures consistently use ValueError.

import hashlib
import json
import math
import re
from collections import Counter

MAX_INTERFACES = 1000
MAX_COLUMNS = 5000
MAX_FILTERS = 1000
MAX_DOMAIN_VALUES = 100000
MAX_JSON_NODES = 2000000
MAX_JSON_DEPTH = 50
MAX_TEXT_BYTES = 64 * 1024 * 1024


def validate_budget(value):
    counters = {"nodes": 0, "text_bytes": 0}

    def visit(item, depth):
        counters["nodes"] += 1
        if depth > MAX_JSON_DEPTH or counters["nodes"] > MAX_JSON_NODES:
            raise ValueError("Metadata exceeds JSON node/depth budget")
        if isinstance(item, str):
            counters["text_bytes"] += len(item.encode())
            if counters["text_bytes"] > MAX_TEXT_BYTES:
                raise ValueError("Metadata exceeds text byte budget")
        elif isinstance(item, dict):
            for key, child in item.items():
                if not isinstance(key, str):
                    raise ValueError("Metadata object keys must be strings")
                visit(key, depth + 1)
                visit(child, depth + 1)
        elif isinstance(item, list):
            for child in item:
                visit(child, depth + 1)
        elif item is None or type(item) in (bool, int) or type(item) is float and math.isfinite(item):
            pass
        else:
            raise ValueError("Metadata must contain finite JSON values")

    visit(value, 0)
    return {
        **counters,
        "max_nodes": MAX_JSON_NODES,
        "max_depth": MAX_JSON_DEPTH,
        "max_text_bytes": MAX_TEXT_BYTES,
    }


def fingerprint(value):
    raw = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def items(value, path, maximum):
    if not isinstance(value, list) or len(value) > maximum:
        raise ValueError(f"{path}: expected bounded list")
    return value


def name(value, path):
    if not isinstance(value, str) or not value or len(value) > 10000:
        raise ValueError(f"{path}: expected nonempty bounded string")
    return value


def wrapper(value, path):
    """Unavailable metadata is explicit; malformed success/error wrappers are rejected."""
    if not isinstance(value, dict) or set(value) not in ({"value"}, {"error"}):
        raise ValueError(f"{path}: expected exactly one value/error wrapper")
    if "error" in value:
        error = value["error"]
        if (
            not isinstance(error, dict)
            or not isinstance(error.get("code"), str)
            or not error["code"]
            or any(k in error and type(error[k]) is not bool for k in ("permission", "limit"))
        ):
            raise ValueError(f"{path}: invalid error metadata")
        return None, {
            "code": error["code"],
            "permission": error.get("permission", False),
            "limit": error.get("limit", False),
        }
    return value["value"], None


def optional_wrapper(parent, key, path):
    if key not in parent:
        return None, {
            "code": "metadata_not_observed",
            "permission": False,
            "limit": False,
        }
    return wrapper(parent[key], path)


def column_metadata(columns):
    result, ids = [], set()
    for column in items(columns, "columns", MAX_COLUMNS):
        if not isinstance(column, dict):
            raise ValueError("columns: expected objects")
        caption = name(column.get("name"), "column.name")
        field_id = name(column.get("id"), "column.id")
        if field_id in ids:
            raise ValueError("columns: duplicate field ID")
        ids.add(field_id)
        data_type = name(column.get("type"), "column.type")
        hint = re.fullmatch(r"(ATTR|AVG|SUM|MIN|MAX|COUNT|COUNTD|MEDIAN)\((.+)\)", caption)
        result.append(
            {
                "caption": caption,
                "field_id": field_id,
                "type": data_type,
                "index": column.get("index"),
                "aggregation_caption_hint": {"function": hint[1], "label": hint[2]} if hint else None,
            }
        )
    return result


def column_matches(columns, field):
    exact = [c for c in columns if c["caption"] == field]
    if exact:
        return exact, "exact_caption"
    aggregate = [c for c in columns if (c["aggregation_caption_hint"] or {}).get("label") == field]
    return aggregate, "aggregation_caption_hint" if aggregate else None


def domain_metadata(filter_value):
    domain, error = optional_wrapper(filter_value, "domain", "filter.domain")
    concerns = []
    if error:
        return {"available": False, "error": error}, ["domain_unavailable"]
    if not isinstance(domain, dict):
        raise ValueError("filter.domain.value: expected object")
    values = items(domain.get("values"), "filter.domain.values", MAX_DOMAIN_VALUES)
    count, truncated = domain.get("count"), domain.get("truncated")
    if type(count) is not int or count < 0 or type(truncated) is not bool:
        raise ValueError("filter.domain: invalid count/truncation metadata")
    natives = []
    for cell in values:
        if not isinstance(cell, dict) or "native" not in cell:
            raise ValueError("filter.domain.values: native cell missing")
        fingerprint(cell["native"])
        natives.append(cell["native"])
    complete = not truncated and count == len(values)
    if truncated:
        concerns.append("truncated_domain")
    if count < len(values) or not truncated and count != len(values):
        concerns.append("domain_count_mismatch")
    unique = len({fingerprint(value) for value in natives}) == len(natives)
    if not unique:
        concerns.append("duplicate_native_values")
    if any(type(value) is not str for value in natives):
        concerns.append("unsupported_native_types_for_existing_categorical_adapter")
    if len(values) < 2:
        concerns.append("no_partition_gain")
    types = {}
    for value in natives:
        key = type(value).__name__
        types[key] = types.get(key, 0) + 1
    return {
        "available": True,
        "kind": domain.get("kind", "unknown"),
        "observed_count": count,
        "retained_values": len(values),
        "truncated": truncated,
        "complete_retained_domain": complete,
        "native_types": types,
        "native_nulls": sum(value is None for value in natives),
        "tableau_null_markers": sum(value == "%null%" for value in natives),
        "native_values_sha256": fingerprint(natives),
    }, concerns


def filter_metadata(value, columns):
    if not isinstance(value, dict):
        raise ValueError("filter: expected object")
    field = name(value.get("field"), "filter.field")
    kind = name(value.get("type"), "filter.type")
    selected, exclude = value.get("isAllSelected"), value.get("exclude")
    if (
        selected is not None
        and type(selected) is not bool
        or exclude is not None
        and type(exclude) is not bool
    ):
        raise ValueError("filter: invalid selection flags")
    applied = items(value.get("applied", []), "filter.applied", MAX_DOMAIN_VALUES)
    domain, concerns = domain_metadata(value)
    if kind != "categorical":
        concerns.append("unsupported_filter_kind_for_existing_categorical_adapter")
    if selected is not True:
        concerns.append("existing_subset_or_unknown_selection_must_be_preserved")
    if exclude is not False:
        concerns.append("exclude_or_unknown_exclude_state")
    matches, match_kind = column_matches(columns, field)
    return {
        "field": field,
        "type": kind,
        "is_all_selected": selected,
        "exclude": exclude,
        "applied_count": len(applied),
        "applied_selection_sha256": fingerprint(applied),
        "returned_field_matches": [c["field_id"] for c in matches],
        "returned_match_kind": match_kind,
        "filter_context_only": not matches,
        "domain": domain,
        "partition_candidate": not concerns,
        "partition_status": "requires_relevant_domain_and_selection_probe"
        if not concerns
        else "ineligible_from_observed_metadata",
        "concerns": concerns,
    }


def profile_summary(profile):
    if profile is None:
        return None
    if (
        not isinstance(profile, dict)
        or type(profile.get("records")) is not int
        or profile["records"] < 0
        or not isinstance(profile.get("fields"), dict)
    ):
        raise ValueError("field_profile: invalid profile")
    fields = []
    for key, value in profile["fields"].items():
        name(key, "profile field key")
        if not isinstance(value, dict):
            raise ValueError("field_profile.fields: expected objects")
        counts = {k: value.get(k) for k in ("populated", "null", "empty", "asterisk_markers")}
        if any(type(v) is not int or v < 0 or v > profile["records"] for v in counts.values()):
            raise ValueError("field_profile: invalid field count")
        if sum(counts[k] for k in ("populated", "null", "empty")) != profile["records"]:
            raise ValueError("field_profile: field counts do not reconcile with records")
        fields.append(
            {
                "output_key": key,
                "field_id": value.get("field_id"),
                "caption": value.get("name"),
                **counts,
            }
        )
    return {
        "records": profile["records"],
        "fields": fields,
        "selection_alignment": "not_verified_by_this_audit",
    }


def collection_summary(report):
    if report is None:
        return None
    if not isinstance(report, dict) or not isinstance(report.get("status"), str):
        raise ValueError("collection_report: invalid report")
    for field in ("records", "source_total", "pages"):
        if field in report and (type(report[field]) is not int or report[field] < 0):
            raise ValueError("collection_report: invalid count")
    recipe = report.get("recipe", {})
    if not isinstance(recipe, dict):
        raise ValueError("collection_report: invalid recipe")
    selection = recipe.get("tableau")
    if selection is not None and not isinstance(selection, dict):
        raise ValueError("collection_report: invalid Tableau selection")
    return {
        "status": report["status"],
        "records": report.get("records"),
        "source_total": report.get("source_total"),
        "pages": report.get("pages"),
        "coverage": report.get("coverage"),
        "mode": (selection or {}).get("mode"),
        "sheet": (selection or {}).get("sheet"),
        "worksheet": (selection or {}).get("worksheet"),
        "reported_complete": report["status"] == "complete",
        "selection_alignment": "not_verified_by_this_audit",
    }


def parameter_context(inventory):
    parameters, error = optional_wrapper(inventory, "parameters", "inventory.parameters")
    result = []
    if error is None:
        for parameter in items(parameters, "inventory.parameters", MAX_FILTERS):
            if (
                not isinstance(parameter, dict)
                or not isinstance(parameter.get("current"), dict)
                or "native" not in parameter["current"]
            ):
                raise ValueError("parameter: invalid current value metadata")
            field = name(parameter.get("name"), "parameter.name")
            count, truncated = (
                parameter.get("allowableCount"),
                parameter.get("truncated"),
            )
            if (
                count is not None
                and (type(count) is not int or count < 0)
                or truncated is not None
                and type(truncated) is not bool
            ):
                raise ValueError("parameter: invalid domain count/truncation metadata")
            native = parameter["current"]["native"]
            result.append(
                {
                    "name": field,
                    "current_native_type": type(native).__name__,
                    "current_value_sha256": fingerprint(parameter["current"]),
                    "allowable_count": count,
                    "allowable_truncated": truncated,
                }
            )
        if len({row["name"] for row in result}) != len(result):
            raise ValueError("parameters: duplicate names")
    return {
        "observations": result,
        "metadata_error": error,
        "selection_policy": "retain_current_parameters; candidates require a fresh context probe",
    }


def audit_tableau(inventory, *, field_profile=None, collection_report=None, required_fields=None):
    """Return observed field coverage without decoding rows, changing selections or inferring access."""
    if not isinstance(inventory, dict):
        raise ValueError("inventory: expected object")
    budget = validate_budget(
        {
            "inventory": inventory,
            "field_profile": field_profile,
            "collection_report": collection_report,
            "required_fields": required_fields,
        }
    )
    required = items(
        required_fields if required_fields is not None else [],
        "required_fields",
        MAX_COLUMNS,
    )
    required = [name(field, "required field") for field in required]
    if len(set(required)) != len(required):
        raise ValueError("required_fields: duplicate names")
    interfaces = []
    for sheet in items(inventory.get("sheets"), "inventory.sheets", MAX_INTERFACES):
        if not isinstance(sheet, dict):
            raise ValueError("sheet: expected object")
        sheet_name = name(sheet.get("name"), "sheet.name")
        for worksheet in items(sheet.get("worksheets"), "sheet.worksheets", MAX_INTERFACES):
            if len(interfaces) >= MAX_INTERFACES or not isinstance(worksheet, dict):
                raise ValueError("worksheet: invalid interface count/type")
            worksheet_name = name(worksheet.get("name"), "worksheet.name")
            raw_columns, column_error = optional_wrapper(worksheet, "columns", "worksheet.columns")
            columns = column_metadata(raw_columns) if column_error is None else []
            raw_filters, filter_error = optional_wrapper(worksheet, "filters", "worksheet.filters")
            filters = (
                [filter_metadata(f, columns) for f in items(raw_filters, "worksheet.filters", MAX_FILTERS)]
                if filter_error is None
                else []
            )
            if len({f["field"] for f in filters}) != len(filters):
                raise ValueError("worksheet.filters: duplicate field names")
            tables, table_error = optional_wrapper(worksheet, "tables", "worksheet.tables")
            if table_error is None:
                items(tables, "worksheet.tables", MAX_INTERFACES)
            sources, source_error = optional_wrapper(worksheet, "datasources", "worksheet.datasources")
            source_tables = []
            if source_error is None:
                for source in items(sources, "worksheet.datasources", MAX_INTERFACES):
                    if not isinstance(source, dict):
                        raise ValueError("datasource: expected object")
                    logical, error = optional_wrapper(source, "tables", "datasource.tables")
                    if error is None:
                        items(logical, "datasource.tables", MAX_INTERFACES)
                    source_tables.append(
                        {
                            "name": source.get("name"),
                            "metadata_error": error,
                            "declared_tables": len(logical) if error is None else None,
                        }
                    )
            requirements = []
            for field in required:
                matches, match_kind = column_matches(columns, field)
                filter_matches = [f for f in filters if f["field"] == field]
                status = (
                    "ambiguous_returned_caption"
                    if len(matches) > 1
                    else "returned_exact_caption"
                    if matches and match_kind == "exact_caption"
                    else "returned_aggregation_caption_hint"
                    if matches
                    else "filter_context_only"
                    if filter_matches
                    else "not_observed"
                )
                if column_error is not None and not filter_matches:
                    status = "returned_columns_unavailable"
                requirements.append(
                    {
                        "field": field,
                        "status": status,
                        "returned_field_ids": [c["field_id"] for c in matches],
                        "verified_source_value": False,
                    }
                )
            duplicates = sorted(
                caption for caption, count in Counter(c["caption"] for c in columns).items() if count > 1
            )
            interfaces.append(
                {
                    "sheet": sheet_name,
                    "worksheet": worksheet_name,
                    "mode": "summary_metadata",
                    "columns": columns,
                    "column_error": column_error,
                    "ambiguous_captions": duplicates,
                    "filters": filters,
                    "filter_error": filter_error,
                    "filter_context_only_fields": [f["field"] for f in filters if f["filter_context_only"]],
                    "partition_candidate_fields": [f["field"] for f in filters if f["partition_candidate"]],
                    "underlying_tables": {
                        "metadata_error": table_error,
                        "declared_tables": len(tables) if table_error is None else None,
                        "row_access_verified": False,
                    },
                    "datasource_error": source_error,
                    "datasource_tables": source_tables,
                    "required_fields": requirements,
                }
            )
    return {
        "schema_version": 1,
        "input_budget": budget,
        "workbook": inventory.get("workbook"),
        "active_sheet": inventory.get("active"),
        "parameter_context": parameter_context(inventory),
        "interfaces": interfaces,
        "field_profile": profile_summary(field_profile),
        "collection": collection_summary(collection_report),
        "source_record_completeness": "not_established_by_metadata_audit",
        "source_field_completeness": "not_established_by_metadata_audit",
        "actions_performed": [],
        "limitations": [
            "Returned summary columns, filter-context attributes and underlying data are distinct evidence.",
            "Aggregation hints come from original captions; they do not prove equivalent physical fields.",
            "Partition candidates require fresh relevant-domain and selection probes; counts alone do not prove disjoint or exhaustive rows.",
            "Existing subset and exclusion state must be preserved. Filter membership is provenance, not an invented row value.",
            "Optional collection/profile observations are not verified to match this inventory's effective selection or snapshot.",
        ],
    }
