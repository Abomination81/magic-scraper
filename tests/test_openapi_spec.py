import copy
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

from magic_scraper.openapi_contracts import source_text
from magic_scraper.openapi_spec import build

URL = "https://publisher.test/docs/openapi.json"
FIXTURE = Path(__file__).parent / "fixtures/openapi-event-links.json"


@pytest.fixture
def doc():
    return json.loads(FIXTURE.read_text())


def parsed(doc, **kwargs):
    return build(json.dumps(doc), "json", URL, kwargs.pop("max_operations", 100), **kwargs)


def operation(result, name):
    return next(e for e in result["entities"] if e["kind"] == "operation" and e.get("operationId") == name)


def test_references_webhook_callback_and_response_link_describe_different_directions(doc):
    result = parsed(doc)
    assert result["status"] == "declared"
    ops = [e for e in result["entities"] if e["kind"] == "operation"]
    assert len(ops) == 5
    assert {e["role"] for e in ops} == {"http", "webhook", "callback"}
    assert operation(result, "getExport")["definition_pointer"] == "/components/pathItems/Export/get"
    download = operation(result, "downloadFile")
    assert download["callable_candidates"][0]["url"] == "https://publisher.test/downloads/files/{name}"
    assert download["callable_candidates"][0]["unresolved"]
    for name in ("receiveNotice", "receiveCallback"):
        assert operation(result, name)["application_direction"] == "provider_to_consumer"
        assert operation(result, name)["callable_candidates"] == []
    (link,) = [e for e in result["entities"] if e["kind"] == "response_link"]
    assert link["target_operation"] == "/paths/~1files~1{name}/get"
    assert link["parameter_bindings"][0]["value"] == "$response.body#/filename"
    assert any(
        e["source"] == link["pointer"] and e["relation"] == "links_to_operation" for e in result["relations"]
    )


def test_long_operation_identity_is_not_truncated_before_link_resolution(doc):
    identity = "download-" + "a" * 400
    doc["paths"]["/files/{name}"]["get"]["operationId"] = identity
    doc["components"]["pathItems"]["Export"]["get"]["responses"]["200"]["links"]["download"] = {
        "operationId": identity
    }
    result = parsed(doc)
    assert operation(result, identity)["operationId"] == identity
    (link,) = [e for e in result["entities"] if e["kind"] == "response_link"]
    assert not link["unresolved"] and link["target_operation"] == "/paths/~1files~1{name}/get"


@pytest.mark.parametrize("server", ["https://publisher.test/api?tenant=1", "https://publisher.test/api#part"])
def test_server_query_and_fragment_are_retained_without_inventing_request_urls(doc, server):
    doc["paths"]["/files/{name}"]["get"]["servers"] = [{"url": server}]
    result = parsed(doc)
    value = operation(result, "downloadFile")
    assert value["callable_candidates"] == [] and value["servers"][0]["unresolved"]
    assert value["servers"][0]["url_template"] == server
    assert any(i["reason"] == "unsupported_server_url" for i in result["issues"])


def test_yaml_source_and_schema_examples_remain_declarations(doc):
    doc["components"]["schemas"]["Notice"]["examples"] = [
        {"id": "example", "url": "https://publisher.test/do-not-fetch"}
    ]
    raw = yaml.safe_dump(doc, allow_unicode=True)
    result = build(raw, "yaml", URL, 100)
    assert result["status"] == "declared" and source_text(result) == raw
    assert "record_count_observed" not in json.dumps(result["entities"])
    assert all("do-not-fetch" not in json.dumps(e) for e in result["entities"])


@pytest.mark.parametrize("version", ["4.0.0", "3.1.1-beta", 3, None])
def test_unsupported_version_stays_visible_without_guessing_operations(doc, version):
    doc["openapi"] = version
    result = parsed(doc)
    assert result["status"] == "unsupported" and not result["entities"]
    assert result["issues"][0]["reason"] == "unsupported_openapi_version"


def test_parameter_overrides_required_locations_and_relative_servers(doc):
    path = doc["paths"]["/files/{name}"]
    path["parameters"] = [
        {"name": "name", "in": "path", "required": True},
        {"name": "limit", "in": "query", "required": True},
    ]
    path["get"]["parameters"] = [
        {"name": "name", "in": "path", "required": True},
        {"name": "limit", "in": "query", "required": False},
        {"name": "account", "in": "header", "required": True},
    ]
    path["get"]["servers"] = [{"url": "../alternate"}]
    value = operation(parsed(doc), "downloadFile")
    assert len(value["parameters"]) == 3
    assert not next(p for p in value["parameters"] if p["name"] == "limit")["required"]
    (candidate,) = value["callable_candidates"]
    assert candidate["url"] == "https://publisher.test/alternate/files/{name}"
    assert candidate["unresolved"] and {p["in"] for p in candidate["required_parameters"]} == {
        "path",
        "header",
    }


def test_server_variables_use_declared_defaults_and_remain_visible(doc):
    doc["paths"]["/files/{name}"]["get"]["servers"] = [
        {
            "url": "https://{tenant}.publisher.test/{version}",
            "variables": {"tenant": {"default": "demo", "enum": ["demo"]}, "version": {"default": "v1"}},
        }
    ]
    value = operation(parsed(doc), "downloadFile")
    assert value["callable_candidates"][0]["url"] == "https://demo.publisher.test/v1/files/{name}"
    assert [v["name"] for v in value["servers"][0]["variables"]] == ["tenant", "version"]


def test_required_query_parameters_are_unresolved_templates(doc):
    doc["paths"]["/subscribe"]["post"]["parameters"] = [
        {"name": "q", "in": "query", "required": True},
        {"name": "x", "in": "cookie", "required": True},
    ]
    value = operation(parsed(doc), "subscribe")
    (candidate,) = value["callable_candidates"]
    assert parse_qs(urlsplit(candidate["url"]).query) == {"q": ["{q}"]} and candidate["unresolved"]
    assert {p["in"] for p in candidate["required_parameters"]} == {"query", "cookie"}


def test_referenced_callback_preserves_actual_definition_locations(doc):
    callback = doc["paths"]["/subscribe"]["post"]["callbacks"]["notice"]
    doc["components"]["callbacks"] = {"NoticeCallback": callback}
    doc["paths"]["/subscribe"]["post"]["callbacks"]["notice"] = {
        "$ref": "#/components/callbacks/NoticeCallback"
    }
    value = operation(parsed(doc), "receiveCallback")
    assert value["pointer"].startswith("/paths/~1subscribe/post/callbacks/notice/")
    assert (
        value["definition_pointer"] == "/components/callbacks/NoticeCallback/{$request.body#~1callback}/post"
    )
    assert value["request_body"]["definition_pointer"].startswith("/components/callbacks/NoticeCallback/")


def test_response_header_schema_and_request_body_schema_are_distinct(doc):
    doc["components"]["headers"] = {"Location": {"schema": {"type": "string", "format": "uri"}}}
    doc["paths"]["/subscribe"]["post"]["responses"]["202"]["headers"] = {
        "Location": {"$ref": "#/components/headers/Location"}
    }
    result = parsed(doc)
    response = next(e for e in result["entities"] if e["pointer"] == "/paths/~1subscribe/post/responses/202")
    (header,) = response["headers"]
    assert header["schema"]["fields"][0]["schema_pointer"] == "/components/headers/Location/schema"
    request = operation(result, "receiveNotice")["request_body"]
    assert any(f["path"] == "/id" for f in request["content"][0]["schema"]["fields"])


@pytest.mark.parametrize("kind", ["duplicate_id", "shared_definition"])
def test_links_require_unique_operation_target(doc, kind):
    if kind == "duplicate_id":
        doc["paths"]["/duplicate"] = copy.deepcopy(doc["paths"]["/files/{name}"])
        doc["components"]["pathItems"]["Export"]["get"]["responses"]["200"]["links"]["download"] = {
            "operationId": "downloadFile"
        }
    else:
        doc["paths"]["/second-export"] = {"$ref": "#/components/pathItems/Export"}
        doc["paths"]["/files/{name}"]["get"]["responses"]["200"]["links"] = {
            "export": {"operationRef": "#/components/pathItems/Export/get"}
        }
    result = parsed(doc)
    assert result["status"] == "partial"
    assert any(i["reason"] == "missing_or_ambiguous_link_target" for i in result["issues"])
    assert any(
        e["kind"] == "response_link" and e["unresolved"] and e["target_operation"] is None
        for e in result["entities"]
    )


def test_explicit_empty_security_overrides_document_requirement(doc):
    doc["security"] = [{"signed": ["read"]}, {}]
    doc["paths"]["/files/{name}"]["get"]["security"] = []
    result = parsed(doc)
    assert operation(result, "downloadFile")["security"] == []
    inherited = operation(result, "subscribe")["security"]
    assert inherited[0]["schemes"][0]["name"] == "signed" and inherited[1]["schemes"] == []


@pytest.mark.parametrize("field,value", [("in", {}), ("in", []), ("name", {}), ("name", None)])
def test_malformed_parameter_identity_is_reported_without_crashing(doc, field, value):
    doc["paths"]["/files/{name}"]["get"]["parameters"][0][field] = value
    result = parsed(doc)
    assert any(i["reason"] == "invalid_parameter_identity" for i in result["issues"])


def test_bounds_and_large_link_values_leave_explicit_partial_result(doc):
    small = parsed(doc, max_entities=2)
    assert len(small["entities"]) == 2 and small["entities_omitted"]
    small = parsed(doc, max_operations=1)
    assert (
        len([e for e in small["entities"] if e["kind"] == "operation"]) == 1 and small["operations_omitted"]
    )
    doc["components"]["pathItems"]["Export"]["get"]["responses"]["200"]["links"]["download"]["parameters"][
        "name"
    ] = "a" * 10000
    result = parsed(doc)
    link = next(e for e in result["entities"] if e["kind"] == "response_link")
    assert link["parameter_bindings"][0]["value_retained"] is False
    assert any(i["reason"] == "link_binding_value_limit" for i in result["issues"])


def test_snapshot_projection_is_identical_across_hash_seeds(doc, tmp_path):
    doc["paths"]["/files/{name}"]["post"] = {
        "operationId": "uploadFile",
        "responses": {"204": {"description": "Done"}},
    }
    path = tmp_path / "input.json"
    path.write_text(json.dumps(doc))
    script = "import json,sys;from pathlib import Path;from magic_scraper.openapi_spec import build;print(json.dumps(build(Path(sys.argv[1]).read_text(),'json',sys.argv[2],100)))"
    values = []
    for seed in ("1", "2"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        values.append(subprocess.check_output([sys.executable, "-c", script, str(path), URL], env=env))
    assert values[0] == values[1]
