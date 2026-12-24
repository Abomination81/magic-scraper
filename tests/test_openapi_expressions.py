import pytest

from magic_scraper.jsonl_reader import Number
from magic_scraper.openapi_expressions import Exchange, evaluate, json_text, pointer_value, read_json


@pytest.fixture
def exchange():
    response = read_json(
        '{"nil":null,"no":false,"zero":0,"empty":"","fraction":1.0000000000000001,"huge":99999999999999999999999999999,"minus":-0,"obj":{"$number":"literal"},"rows":[{"a/b~c":"found"}],"a%2Fb":"percent"}'
    )
    assert response.found
    return Exchange(
        url="https://publisher.test/api/exports/7?name=a%20b&blank=&many=1&many=2",
        method="get",
        status=201,
        response_body=response.value,
        request_body={"ids": [1, 2]},
        path_values={"id": "7"},
        request_headers=[("ACCEPT", "application/json"), ("Authorization", "private")],
        response_headers=[("X-File", "export.csv"), ("X-Multi", "one"), ("x-multi", "two")],
        parameters=[
            {"in": "path", "name": "id"},
            {"in": "query", "name": "name"},
            {"in": "query", "name": "blank"},
            {"in": "query", "name": "many"},
            {"in": "header", "name": "accept"},
            {"in": "header", "name": "authorization"},
        ],
    )


@pytest.mark.parametrize(
    "expression,value",
    [
        ("$method", "GET"),
        ("$statusCode", "201"),
        ("$request.path.id", "7"),
        ("$request.query.name", "a b"),
        ("$request.query.blank", ""),
        ("$request.header.Accept", "application/json"),
        ("$response.header.x-file", "export.csv"),
        ("$request.body#/ids/1", 2),
        ("$response.body#/rows/0/a~1b~0c", "found"),
        ("$response.body#/a%2Fb", "percent"),
        ("$response.body#/nil", None),
        ("$response.body#/no", False),
        ("$response.body#/zero", 0),
        ("$response.body#/empty", ""),
    ],
)
def test_runtime_locations_and_falsy_values_are_present(exchange, expression, value):
    result = evaluate(expression, exchange)
    assert result.found and result.value == value and type(result.value) is type(value)


def test_number_lexemes_remain_distinct_from_strings_and_reserved_objects(exchange):
    for key, text in [
        ("fraction", "1.0000000000000001"),
        ("huge", "99999999999999999999999999999"),
        ("minus", "-0"),
    ]:
        result = evaluate("$response.body#/" + key, exchange)
        assert result.found and isinstance(result.value, Number) and str(result.value) == text
        assert json_text(result.value) == text
    result = evaluate("$response.body#/obj", exchange)
    assert result.value == {"$number": "literal"} and json_text(result.value) == '{"$number":"literal"}'


@pytest.mark.parametrize(
    "expression,reason",
    [
        ("$response.body#/missing", "pointer_value_missing"),
        ("$response.body#/nil/child", "pointer_container_missing"),
        ("$request.path.missing", "undeclared_request_parameter"),
        ("$request.query.NAME", "undeclared_request_parameter"),
        ("$request.query.many", "ambiguous_query_value"),
        ("$response.header.X-MULTI", "ambiguous_header_value"),
        ("$request.header.Authorization", "credential_header_requires_scoped_binding"),
        ("$response.body#/rows/00", "invalid_array_index"),
        ("$response.body#/rows/١", "invalid_array_index"),
        ("$response.body#/rows/-", "invalid_array_index"),
        ("$response.body#/rows/3", "pointer_value_missing"),
        ("$response.body#/rows~3", "invalid_json_pointer"),
        ("$response.body#/a/b", "pointer_value_missing"),
        ("$response.query.name", "unsupported_runtime_expression"),
        ("$unknown", "unknown_runtime_expression"),
    ],
)
def test_unresolved_expressions_never_fabricate_values(exchange, expression, reason):
    result = evaluate(expression, exchange)
    assert not result.found and result.reason == reason


def test_unavailable_body_differs_from_present_null():
    missing = Exchange(url="https://publisher.test", method="GET", status=204)
    assert evaluate("$response.body", missing).reason == "body_unavailable"
    missing.response_body = None
    assert evaluate("$response.body", missing).found and evaluate("$response.body#", missing).value is None


def test_whole_body_and_embedded_expressions_preserve_numeric_spelling(exchange):
    assert evaluate("$request.body", exchange).value == {"ids": [1, 2]}
    assert evaluate("$url", exchange).value == exchange.url
    value = evaluate("file-{$request.path.id}-{$response.body#/fraction}.csv", exchange)
    assert value.found and value.value == "file-7-1.0000000000000001.csv"
    assert evaluate("{$response.body#/nil}", exchange).value == "null"
    assert evaluate("{$response.body#/no}", exchange).value == "false"
    assert evaluate("{$request.body}", exchange).value == '{"ids":[1,2]}'
    assert evaluate("literal {braces}", exchange).value == "literal {braces}"
    assert not evaluate("missing-{$response.body#/missing}", exchange).found


@pytest.mark.parametrize(
    "expression,reason",
    [
        ("{$method", "invalid_embedded_expression"),
        ("{$request.body#/{nested}}", "invalid_embedded_expression"),
        ("{$method}" * 33, "embedded_expression_limit"),
        ("雪" * 3000, "expression_byte_limit"),
        ("\ud800", "invalid_expression_unicode"),
    ],
)
def test_expression_bounds_are_explicit(exchange, expression, reason):
    assert evaluate(expression, exchange).reason == reason


@pytest.mark.parametrize(
    "raw,reason",
    [
        ('{"id":1,"id":2}', "duplicate_json_key"),
        ("[NaN]", "nonfinite_json_literal"),
        ('"\\ud800"', "unpaired_unicode_surrogate"),
        ("[", "malformed_json_line"),
        ("[" * 65 + "0" + "]" * 65, "json_depth_budget"),
        ('"' + "a" * 2_000_000 + '"', "body_byte_limit"),
    ],
)
def test_ambiguous_or_unbounded_source_bodies_are_rejected(raw, reason):
    assert read_json(raw).reason == reason


def test_queries_use_strict_decoding_and_declared_parameters(exchange):
    exchange.url = "https://publisher.test/?name=%FF"
    assert evaluate("$request.query.name", exchange).reason == "invalid_or_oversized_query"
    exchange.url = "https://publisher.test/?name=%ZZ"
    assert evaluate("$request.query.name", exchange).reason == "invalid_query_encoding"
    exchange.parameters = [{"in": "query", "name": "token"}]
    exchange.url = "https://publisher.test/?token=private"
    assert evaluate("$request.query.token", exchange).reason == "credential_parameter_requires_scoped_binding"


def test_object_numeric_keys_do_not_inherit_array_index_restrictions():
    assert pointer_value({"01": "object", "": "empty"}, "/01").value == "object"
    assert pointer_value({"": "empty"}, "/").value == "empty"
