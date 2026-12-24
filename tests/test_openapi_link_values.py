import json
from pathlib import Path

import pytest
import yaml

from magic_scraper.openapi_expressions import Exchange, read_json
from magic_scraper.openapi_link_values import bind_link
from magic_scraper.openapi_runtime import match_exchange, response_links
from magic_scraper.openapi_spec import build


@pytest.fixture
def doc():
    return json.loads((Path(__file__).parent / "fixtures/response-link.json").read_text())["document"]


def resolve(doc, response='{"filename":"catalog.csv"}', syntax="json", status=200):
    text = json.dumps(doc) if syntax == "json" else yaml.safe_dump(doc)
    return resolve_text(text, response, syntax, status)


def resolve_text(text, response, syntax="json", status=200):
    contract = build(text, syntax, "https://publisher.test/docs/openapi.json", 100)
    parsed = read_json(response)
    assert parsed.found
    exchange = Exchange("https://publisher.test/api/exports/7", "GET", status, response_body=parsed.value)
    matched = match_exchange([contract], exchange)
    assert matched.found
    links = response_links(matched.value, status)
    assert links.found and len(links.value) == 1
    return bind_link(matched.value, links.value[0], exchange)


def link(doc):
    return doc["components"]["pathItems"]["Export"]["get"]["responses"]["200"]["links"]["download"]


@pytest.mark.parametrize("syntax", ["json", "yaml"])
def test_observed_response_link_derives_exact_download_path(doc, syntax):
    result = resolve(doc, syntax=syntax)
    assert result.found and result.value["urls"] == ["https://publisher.test/downloads/files/catalog.csv"]


@pytest.mark.parametrize(
    "filename,encoded",
    [
        ("a/b.csv", "a%2Fb.csv"),
        ("a%2Fb.csv", "a%252Fb.csv"),
        ("a b.csv", "a%20b.csv"),
        ("雪.csv", "%E9%9B%AA.csv"),
        ("a?b#c.csv", "a%3Fb%23c.csv"),
        ("{id}.csv", "%7Bid%7D.csv"),
        (False, "false"),
        (0, "0"),
    ],
)
def test_path_values_preserve_data_without_introducing_route_components(doc, filename, encoded):
    result = resolve(doc, json.dumps({"filename": filename}))
    assert result.found and result.value["urls"] == ["https://publisher.test/downloads/files/" + encoded]


@pytest.mark.parametrize("filename", [None, [], {}, "", ".", ".."])
def test_unsupported_or_ambiguous_path_values_remain_unresolved(doc, filename):
    assert not resolve(doc, json.dumps({"filename": filename})).found


def test_missing_value_is_not_serialized_as_null_or_empty(doc):
    assert resolve(doc, "{}").reason == "required_link_value_unresolved:pointer_value_missing"


def test_large_numeric_body_and_literal_values_keep_exact_spelling(doc):
    result = resolve(doc, '{"filename":9007199254740993.0000000000001}')
    assert result.value["urls"][0].endswith("/9007199254740993.0000000000001")
    link(doc)["parameters"]["name"] = "NUMERIC_PLACEHOLDER"
    raw = json.dumps(doc).replace('"NUMERIC_PLACEHOLDER"', "9007199254740993.0000000000001")
    assert resolve_text(raw, "{}").value["urls"][0].endswith("/9007199254740993.0000000000001")
    raw = yaml.safe_dump(doc).replace("NUMERIC_PLACEHOLDER", "9007199254740993.0000000000001")
    assert resolve_text(raw, "{}", "yaml").value["urls"][0].endswith("/9007199254740993.0000000000001")


def test_link_server_overrides_target_server_with_its_own_relative_base(doc):
    link(doc)["server"] = {
        "url": "../{version}",
        "variables": {"version": {"default": "archive", "enum": ["archive"]}},
    }
    assert resolve(doc).value["urls"] == ["https://publisher.test/archive/files/catalog.csv"]
    link(doc)["server"]["variables"]["version"]["default"] = "wrong"
    assert resolve(doc).reason == "link_server_variable_unresolved"


def test_unresolved_target_server_variable_cannot_borrow_a_path_binding(doc):
    doc["paths"]["/files/{name}"]["get"]["servers"] = [{"url": "/{name}", "variables": {"name": {}}}]
    assert resolve(doc).reason == "target_server_unresolved"


def test_qualified_parameters_resolve_location_and_optional_missing_values_stay_absent(doc):
    target = doc["paths"]["/files/{name}"]["get"]
    target["parameters"].extend([{"name": "name", "in": "query"}, {"name": "optional", "in": "query"}])
    assert resolve(doc).reason == "ambiguous_link_parameter"
    link(doc)["parameters"] = {
        "path.name": "$response.body#/filename",
        "query.name": False,
        "optional": "$response.body#/missing",
    }
    result = resolve(doc)
    assert result.value["urls"] == ["https://publisher.test/downloads/files/catalog.csv?name=false"]
    assert result.value["omitted_parameters"] == [
        {"in": "query", "name": "optional", "reason": "pointer_value_missing"}
    ]


def test_non_url_credentials_request_bodies_and_non_get_targets_do_not_become_candidates(doc):
    target = doc["paths"]["/files/{name}"]["get"]
    target["parameters"].append({"name": "Authorization", "in": "header", "required": True})
    assert resolve(doc).reason == "required_target_parameter_missing"
    link(doc)["parameters"]["header.Authorization"] = "private"
    assert resolve(doc).reason == "credential_parameter_requires_scoped_binding"
    del link(doc)["parameters"]["header.Authorization"]
    target["parameters"].pop()
    link(doc)["requestBody"] = {"value": "ignored?"}
    assert resolve(doc).reason == "get_request_body_binding_not_supported"
    del link(doc)["requestBody"]
    doc["paths"]["/files/{name}"]["post"] = doc["paths"]["/files/{name}"].pop("get")
    link(doc)["operationRef"] = "#/paths/~1files~1{name}/post"
    assert resolve(doc).reason == "target_is_not_an_ordinary_get"


@pytest.mark.parametrize("missing", ["parameter", "body", "duplicate", "malformed_location"])
def test_unresolved_request_contract_cannot_silently_drop_required_inputs(doc, missing):
    target = doc["paths"]["/files/{name}"]["get"]
    if missing == "parameter":
        target["parameters"].append({"$ref": "./unresolved.json#/parameters/access"})
    elif missing == "body":
        target["requestBody"] = {"$ref": "#/components/requestBodies/Missing"}
    elif missing == "duplicate":
        target["parameters"].append(dict(target["parameters"][0]))
    else:
        target["parameters"].append({"name": "unrecognized", "in": []})
    assert resolve(doc).reason == "target_request_contract_incomplete"
