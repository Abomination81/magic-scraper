from magic_scraper.openapi_refs import OpenAPIResolver
from magic_scraper.openapi_schema import summarize
import pytest


URL = "https://publisher.test/docs/openapi.json"


def test_referenced_path_retains_original_locations_of_sibling_and_inherited_methods():
    doc = {
        "openapi": "3.1.1",
        "components": {"pathItems": {"Base": {"get": {"operationId": "get"}}}},
        "paths": {
            "/one": {
                "$ref": "#/components/pathItems/Base",
                "post": {"operationId": "post"},
            }
        },
    }
    resolver = OpenAPIResolver(doc, URL)
    item = resolver.object(doc["paths"]["/one"], "/paths/~1one", kind="path_item")
    assert item.value["get"]["operationId"] == "get"
    assert item.location("get") == "/components/pathItems/Base/get"
    assert item.location("post") == "/paths/~1one/post"
    assert not resolver.issues


def test_path_reference_conflict_is_explicit_instead_of_choosing_one_method():
    doc = {"openapi": "3.1.1", "base": {"get": {"operationId": "original"}}}
    resolver = OpenAPIResolver(doc, URL)
    assert (
        resolver.object(
            {"$ref": "#/base", "get": {"operationId": "changed"}},
            "/paths/~1one",
            kind="path_item",
        )
        is None
    )
    assert resolver.issues[0]["reason"] == "path_item_reference_conflict"


def test_reference_annotation_siblings_differ_between_versions():
    for version in ("3.0.3", "3.1.1"):
        doc = {
            "openapi": version,
            "response": {"description": "Original", "content": {}},
        }
        resolver = OpenAPIResolver(doc, URL)
        value = resolver.object(
            {
                "$ref": "#/response",
                "description": "Override",
                "content": {"invented": {}},
            },
            "/occurrence",
        )
        assert value.value["description"] == ("Override" if version == "3.1.1" else "Original")
        assert value.value["content"] == {}
        assert value.location("content") == "/response/content"
        assert any(i["reason"] == "reference_siblings_ignored" for i in resolver.issues)


def test_local_absolute_fragments_escape_and_reference_cycles():
    doc = {
        "openapi": "3.1.1",
        "components": {"a/b~c": {"description": "Found"}},
        "cycle": {"$ref": "#/cycle"},
    }
    resolver = OpenAPIResolver(doc, URL)
    found = resolver.object({"$ref": URL + "#/components/a~1b%7E0c"}, "/use")
    assert found.value["description"] == "Found" and found.definition == "/components/a~1b~0c"
    assert resolver.object({"$ref": "#/cycle"}, "/loop") is None
    assert resolver.object({"$ref": "https://external.test/definition"}, "/remote") is None
    assert {"reference_cycle", "external_or_unsupported_reference"} <= {i["reason"] for i in resolver.issues}


def test_openapi31_schema_ref_siblings_remain_conjunctive_with_real_source_pointers():
    schema = {
        "$ref": "#/components/schemas/Base",
        "required": ["extra"],
        "properties": {"extra": {"type": "boolean"}},
    }
    doc = {
        "openapi": "3.1.1",
        "components": {
            "schemas": {
                "Base": {"type": "object", "properties": {"id": {"type": "string"}}},
                "Extended": schema,
            }
        },
    }
    resolver = OpenAPIResolver(doc, URL)
    result = summarize(resolver, schema, "/components/schemas/Extended")
    fields = {f["path"]: f for f in result["fields"] if f["path"]}
    assert set(fields) == {"/id", "/extra"}
    assert fields["/id"]["schema_pointer"] == "/components/schemas/Base/properties/id"
    assert fields["/extra"]["schema_pointer"] == "/components/schemas/Extended/properties/extra"
    assert fields["/extra"]["required_in_parent"]
    assert fields["/id"]["branches"][0]["keyword"] == "$ref"
    assert not resolver.issues


def test_openapi30_schema_reference_siblings_are_not_invented_fields():
    schema = {"$ref": "#/base", "properties": {"invented": {"type": "string"}}}
    doc = {"openapi": "3.0.3", "base": {"properties": {"id": {"type": "integer"}}}}
    resolver = OpenAPIResolver(doc, URL)
    result = summarize(resolver, schema, "/schema")
    assert {f["path"] for f in result["fields"]} == {"", "/id"}
    assert any(i["reason"] == "schema_reference_siblings_ignored_in_openapi30" for i in resolver.issues)


def test_schema_id_does_not_make_local_fragment_resolve_against_wrong_document():
    schema = {
        "$id": "https://other.test/schema",
        "properties": {"self": {"$ref": "#/base"}, "literal": {"type": "string"}},
    }
    resolver = OpenAPIResolver({"openapi": "3.1.1", "base": {"type": "integer"}}, URL)
    result = summarize(resolver, schema, "/schema")
    assert "/literal" in {f["path"] for f in result["fields"]}
    assert "/self" not in {f["path"] for f in result["fields"]}
    assert any(i["reason"] == "schema_reference_base_unresolved" for i in resolver.issues)


def test_schema_recursion_and_budget_leave_bounded_explicit_summaries():
    schema = {
        "properties": {
            "again": {"$ref": "#/schema"},
            **{str(i): {"type": "string"} for i in range(200)},
        }
    }
    resolver = OpenAPIResolver({"openapi": "3.1.1", "schema": schema}, URL)
    result = summarize(resolver, schema, "/schema")
    assert len(result["fields"]) == 128 and result["truncated"]
    assert {"reference_cycle", "schema_summary_limit"} <= {i["reason"] for i in resolver.issues}


@pytest.mark.parametrize("index", ["00", "01", "١", "-1", "+1"])
def test_noncanonical_array_reference_indices_are_unresolved(index):
    resolver = OpenAPIResolver({"openapi": "3.1.1", "values": [{}, {}]}, URL)
    assert resolver.target("#/values/" + index, "/ref") is None
    assert resolver.issues[0]["reason"] == "unresolved_reference"


def test_unknown_schema_dialect_is_explicit_and_can_be_overridden():
    resolver = OpenAPIResolver({"openapi": "3.1.1", "jsonSchemaDialect": "https://example.test/custom"}, URL)
    schema = {"type": "object", "properties": {"id": {"type": "string"}}}
    assert summarize(resolver, schema, "/schema")["fields"] == []
    assert resolver.issues[0]["reason"] == "unsupported_schema_dialect"
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    assert {f["path"] for f in summarize(resolver, schema, "/schema")["fields"]} == {"", "/id"}
    schema["properties"]["id"]["$schema"] = "https://example.test/other"
    assert {f["path"] for f in summarize(resolver, schema, "/schema")["fields"]} == {""}


def test_openapi30_does_not_apply_31_keywords_or_misclassify_additional_properties_boolean():
    resolver = OpenAPIResolver({"openapi": "3.0.3"}, URL)
    schema = {"type": ["string", "null"], "prefixItems": [{"type": "integer"}], "additionalProperties": False}
    result = summarize(resolver, schema, "/schema")
    assert len(result["fields"]) == 2 and result["fields"][0]["types"] == []
    assert result["fields"][1]["allowed"] is False
    reasons = {i["reason"] for i in resolver.issues}
    assert reasons == {"schema_keyword_not_supported_by_openapi30", "schema_type_not_supported_by_openapi30"}


@pytest.mark.parametrize(
    "schema,nullable",
    [
        ({"nullable": True}, False),
        ({"type": "string", "nullable": True}, True),
        ({"type": ["string"], "nullable": True}, False),
    ],
)
def test_openapi30_nullable_only_applies_with_a_valid_type_in_the_same_object(schema, nullable):
    resolver = OpenAPIResolver({"openapi": "3.0.3"}, URL)
    result = summarize(resolver, schema, "/schema")
    assert result["fields"][0]["nullable"] is nullable
