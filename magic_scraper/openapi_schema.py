"""Bounded OpenAPI schema summaries that keep reference siblings conjunctive."""

from .asyncapi_refs import pointer

SUPPORTED_DIALECTS = {
    "https://spec.openapis.org/oas/3.1/dialect/base",
    "https://json-schema.org/draft/2020-12/schema",
}


def summarize(resolver, value, at, *, field_limit=128):
    fields = []
    truncated = False
    dialect = resolver.document.get("jsonSchemaDialect", "https://spec.openapis.org/oas/3.1/dialect/base")
    if isinstance(value, dict):
        dialect = value.get("$schema", dialect)
    if resolver.v31 and (not isinstance(dialect, str) or dialect not in SUPPORTED_DIALECTS):
        resolver.issue(at, "unsupported_schema_dialect", dialect)
        return {"fields": [], "truncated": False, "dialect": str(dialect)[:300], "summary_only": True}

    def walk(
        value,
        source,
        path,
        segments,
        depth,
        branches,
        required,
        ancestors,
        foreign_base,
    ):
        nonlocal truncated
        resolver.schema_visits += 1
        if (
            len(fields) >= field_limit
            or resolver.schema_visits > 20000
            or depth > 8
            or len(path) > 1000
            or len(source) > 8000
        ):
            truncated = True
            return
        if isinstance(value, bool):
            if not resolver.v31 and not source.endswith("/additionalProperties"):
                resolver.issue(source, "boolean_schema_not_supported_by_openapi30")
            fields.append(
                {
                    "path": path,
                    "path_segments": segments,
                    "schema_pointer": source,
                    "allowed": value,
                    "branches": branches,
                    "required_in_parent": required,
                }
            )
            return
        if not isinstance(value, dict):
            resolver.issue(source, "expected_schema")
            return
        if (
            resolver.v31
            and "$schema" in value
            and (not isinstance(value["$schema"], str) or value["$schema"] not in SUPPORTED_DIALECTS)
        ):
            resolver.issue(source, "unsupported_schema_dialect", value["$schema"])
            return
        if not resolver.v31:
            unsupported = {
                "$id",
                "$schema",
                "$dynamicRef",
                "$recursiveRef",
                "prefixItems",
                "unevaluatedProperties",
                "contains",
                "if",
                "then",
                "else",
                "patternProperties",
                "dependentSchemas",
            } & value.keys()
            for keyword in sorted(unsupported):
                resolver.issue(pointer(source, keyword), "schema_keyword_not_supported_by_openapi30")
            value = {key: child for key, child in value.items() if key not in unsupported}
        if "$id" in value:
            foreign_base = True
            resolver.issue(source, "schema_resource_id_retained_without_rebasing")
        if "$ref" in value:
            if foreign_base:
                resolver.issue(source, "schema_reference_base_unresolved", value["$ref"])
            else:
                target = resolver.target(value["$ref"], pointer(source, "$ref"), ancestors)
                if target is not None:
                    child, location = target
                    walk(
                        child,
                        location,
                        path,
                        segments,
                        depth + 1,
                        [
                            *branches,
                            {
                                "keyword": "$ref",
                                "pointer": pointer(source, "$ref"),
                                "target": location,
                            },
                        ],
                        required,
                        (*ancestors, location),
                        foreign_base,
                    )
            siblings = {key: child for key, child in value.items() if key != "$ref"}
            if not resolver.v31:
                if siblings:
                    resolver.issue(source, "schema_reference_siblings_ignored_in_openapi30")
                return
            if not siblings:
                return
            value = siblings
        for keyword in ("$dynamicRef", "$recursiveRef"):
            if keyword in value:
                resolver.issue(
                    pointer(source, keyword),
                    "dynamic_schema_reference_retained_without_resolution",
                    value[keyword],
                )
        types = value.get("type", [])
        if not resolver.v31 and "type" in value and (not isinstance(types, str) or types == "null"):
            resolver.issue(source, "schema_type_not_supported_by_openapi30")
            types = []
        types = [types] if isinstance(types, str) else types
        if (
            not isinstance(types, list)
            or any(
                t
                not in {
                    "object",
                    "array",
                    "string",
                    "integer",
                    "number",
                    "boolean",
                    "null",
                }
                for t in types
                if isinstance(t, str)
            )
            or any(not isinstance(t, str) for t in types)
        ):
            resolver.issue(source, "invalid_schema_type")
            types = []
        fields.append(
            {
                "path": path,
                "path_segments": segments,
                "schema_pointer": source,
                "types": types,
                "format": str(value.get("format", ""))[:300],
                "nullable": "null" in types
                or (not resolver.v31 and bool(types) and value.get("nullable") is True),
                "required_in_parent": required,
                "read_only": value.get("readOnly") is True,
                "write_only": value.get("writeOnly") is True,
                "branches": branches,
            }
        )
        names = value.get("required", [])
        if not isinstance(names, list) or any(not isinstance(n, str) for n in names):
            resolver.issue(source, "invalid_required_names")
            names = []
        for name, child in resolver.mapping(value.get("properties", {}), pointer(source, "properties")):
            if len(fields) >= field_limit or resolver.schema_visits >= 20000:
                truncated = True
                break
            walk(
                child,
                pointer(pointer(source, "properties"), name),
                pointer(path, name),
                [*segments, {"property": name}],
                depth + 1,
                branches,
                name in names,
                (*ancestors, source),
                foreign_base,
            )
        for keyword in ("allOf", "anyOf", "oneOf", "prefixItems"):
            values = value.get(keyword, [])
            if not isinstance(values, list):
                resolver.issue(pointer(source, keyword), "expected_schema_array")
                continue
            for index, child in enumerate(values):
                if len(fields) >= field_limit or resolver.schema_visits >= 20000:
                    truncated = True
                    break
                where = pointer(pointer(source, keyword), index)
                tuple_item = keyword == "prefixItems"
                walk(
                    child,
                    where,
                    pointer(path, index) if tuple_item else path,
                    [*segments, {"array_index": index}] if tuple_item else segments,
                    depth + 1,
                    [*branches, {"keyword": keyword, "index": index, "pointer": where}],
                    False if tuple_item else required,
                    (*ancestors, source),
                    foreign_base,
                )
        if "items" in value:
            if isinstance(value["items"], list):
                resolver.issue(
                    pointer(source, "items"),
                    "tuple_items_not_supported_by_openapi_schema",
                )
            else:
                walk(
                    value["items"],
                    pointer(source, "items"),
                    path + "/*",
                    [*segments, {"array_items": True}],
                    depth + 1,
                    branches,
                    False,
                    (*ancestors, source),
                    foreign_base,
                )
        for keyword in (
            "additionalProperties",
            "unevaluatedProperties",
            "contains",
            "not",
            "if",
            "then",
            "else",
        ):
            if keyword not in value:
                continue
            dynamic = keyword in {
                "additionalProperties",
                "unevaluatedProperties",
                "contains",
            }
            where = pointer(source, keyword)
            walk(
                value[keyword],
                where,
                path + "/*" if dynamic else path,
                [*segments, {keyword: True}] if dynamic else segments,
                depth + 1,
                [*branches, {"keyword": keyword, "pointer": where}],
                False if dynamic else required,
                (*ancestors, source),
                foreign_base,
            )
        for keyword in ("patternProperties", "dependentSchemas"):
            if keyword not in value:
                continue
            for name, child in resolver.mapping(value[keyword], pointer(source, keyword)):
                if len(fields) >= field_limit or resolver.schema_visits >= 20000:
                    truncated = True
                    break
                where = pointer(pointer(source, keyword), name)
                dynamic = keyword == "patternProperties"
                walk(
                    child,
                    where,
                    path + "/*" if dynamic else path,
                    [*segments, {"property_pattern": name}] if dynamic else segments,
                    depth + 1,
                    [*branches, {"keyword": keyword, "name": name, "pointer": where}],
                    False if dynamic else required,
                    (*ancestors, source),
                    foreign_base,
                )

    walk(value, at, "", [], 0, [], False, (), False)
    if truncated:
        resolver.issue(at, "schema_summary_limit")
    return {
        "fields": fields,
        "truncated": truncated,
        "dialect": "openapi31_json_schema" if resolver.v31 else "openapi30",
        "summary_only": True,
    }
