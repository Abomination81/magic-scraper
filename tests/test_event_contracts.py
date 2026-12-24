"""Declared event interfaces are evidence, never invented rows or requests."""

import copy
import hashlib
import json
from collections import Counter

import httpx
import pytest
import yaml

from magic_scraper.api_documents import DocumentError, read
from magic_scraper.artifacts import write_bundle
from magic_scraper.asyncapi_spec import build
from magic_scraper.discovery import Discovery, discover
from magic_scraper.event_contracts import inspect, source_text, validate_graph
from magic_scraper.models import DiscoveryRequest
from magic_scraper.transport import Transport

BASE = "https://publisher.test"


def contract(base=BASE):
    return {
        "asyncapi": "3.1.0",
        "info": {"title": "Unicode 雪 event interface", "version": "1.0"},
        "servers": {
            "primary": {
                "host": base.removeprefix("https://").removeprefix("http://"),
                "protocol": "ws",
                "pathname": "/never-connect",
            }
        },
        "channels": {
            "feed/a~b": {
                "address": "feed/{tenant}",
                "parameters": {"tenant": {"description": "Tenant identifier"}},
                "messages": {"record": {"$ref": "#/components/messages/Record"}},
            },
            "same-address": {"address": "feed/{tenant}", "messages": {}},
            "reply": {"address": None, "messages": {"ack": {"payload": {"type": "boolean"}}}},
        },
        "operations": {
            "receive": {
                "action": "receive",
                "channel": {"$ref": "#/channels/feed~1a%7E0b"},
                "reply": {
                    "channel": {"$ref": "#/channels/reply"},
                    "address": {"location": "$message.header#/replyTo"},
                },
            },
            "none": {"action": "send", "channel": {"$ref": "#/channels/feed~1a~0b"}, "messages": []},
        },
        "components": {
            "messages": {
                "Record": {
                    "payload": {
                        "schemaFormat": "application/schema+json;version=draft-07",
                        "schema": {
                            "type": "object",
                            "required": ["id"],
                            "properties": {
                                "id": {"type": "integer"},
                                "on": {"type": "boolean"},
                                "password": {"type": "string"},
                                "*": {"type": "string"},
                                "items": {"type": "array", "items": {"type": "number"}},
                            },
                            "examples": [{"url": base + "/never-fetch", "password": "example-only"}],
                        },
                    }
                }
            },
        },
    }


def entities(snapshot, kind):
    return [e for e in snapshot["entities"] if e["kind"] == kind]


def snapshot(doc, **kw):
    return build(
        json.dumps(doc, ensure_ascii=False),
        "json",
        BASE + "/asyncapi.json",
        kw.pop("max_operations", 100),
        **kw,
    )


@pytest.mark.parametrize(
    "text,syntax",
    [
        ('{"asyncapi":"3.1.0","channels":{},"channels":{}}', "json"),
        ("asyncapi: 3.1.0\nchannels: {}\nchannels: {}", "yaml"),
        ("x: &self [*self]", "yaml"),
        ("x: !!python/object/apply:builtins.str [test]", "yaml"),
        ("x: !!timestamp 2026-01-01", "yaml"),
        ("1: value", "yaml"),
        ("x: !!float .inf", "yaml"),
        ('{"x": NaN}', "json"),
        ("x: {}\n---\ny: {}", "yaml"),
        ("[" * 65 + "0" + "]" * 65, "json"),
        ("[" * 65 + "0" + "]" * 65, "yaml"),
        ("a" * 2_000_001, "yaml"),
    ],
)
def test_ambiguous_or_unbounded_documents_are_rejected(text, syntax):
    with pytest.raises(DocumentError):
        read(text, syntax)


def test_yaml_uses_json_scalar_and_property_semantics():
    assert read("on: true\noff: false\ndate: 2026-01-01\nnothing: null\nempty:\nnumber: 2e3", "yaml") == {
        "on": True,
        "off": False,
        "date": "2026-01-01",
        "nothing": None,
        "empty": None,
        "number": 2000.0,
    }


def test_document_node_budget_prevents_very_wide_input():
    with pytest.raises(DocumentError, match="node bound"):
        read("[" + ",".join("0" for _ in range(100001)) + "]")


def test_reference_inventory_limit_is_reported():
    from magic_scraper.asyncapi_refs import Resolver

    resolver = Resolver({"target": {}})
    for i in range(2001):
        resolver.resolve({"$ref": "#/target"}, "/ref/" + str(i))
    assert len(resolver.references) == 2000
    assert any(i["reason"] == "reference_inventory_limit" for i in resolver.issues)


def test_declared_operation_budget_applies_across_documents():
    d = Discovery(DiscoveryRequest(url=BASE, max_operations=1, allow_private=True))
    inspect(d, contract(), BASE + "/one", "")
    inspect(d, contract(), BASE + "/two", "")
    catalogs = d.report()["event_catalog"]
    assert len(catalogs) == 2
    assert sum(len(entities(c, "operation")) for c in catalogs) == 1
    assert catalogs[1]["max_operations"] == 0 and catalogs[1]["operations_omitted"] == 2
    validate_graph(d.graph)


@pytest.mark.parametrize(
    "syntax,text",
    [
        ("json", '{"asyncapi": "3.1.0", "channels": '),
        ("json", '{"asyncapi":"3.1.0","channels":{},"channels":{}}'),
        ("yaml", "asyncapi: 3.1.0\nchannels: [missing"),
        ("yaml", "asyncapi: 3.1.0\nchannels: &cycle [*cycle]"),
    ],
)
def test_malformed_advertised_documents_stay_visible_without_data(syntax, text):
    from magic_scraper.browser import ingest_exchange

    d = Discovery(DiscoveryRequest(url=BASE, allow_private=True))
    ingest_exchange(d, BASE + "/interface", "GET", 200, text, content_type="application/" + syntax)
    (result,) = d.report()["event_catalog"]
    assert result["status"] == "invalid" and not result["entities"]
    document = next(n for n in d.graph.nodes.values() if n.kind == "event_contract")
    assert source_text(document.attributes["event_contract"]) == text
    (op,) = d.catalog.operations.values()
    assert op.response_kind == "application_state" and op.record_count_observed == 0
    validate_graph(d.graph)


def test_unretained_oversized_contract_and_zero_entity_budget_are_explicit():
    text = json.dumps({"asyncapi": "3.1.0", "info": {}, "description": "a" * 2_000_000})
    result = build(text, "json", BASE, 100)
    assert result["status"] == "invalid" and not result["text_retained"] and not result["source_base64"]
    result = snapshot(contract(), max_entities=0)
    assert result["status"] == "partial" and not result["entities"] and result["entities_omitted"]


def test_schema_alternatives_and_literal_numeric_properties_remain_distinct():
    doc = contract()
    doc["components"]["schemas"] = {
        "Choice": {
            "oneOf": [
                {"type": "object", "required": ["0"], "properties": {"0": {"type": "string"}}},
                {"type": "array", "prefixItems": [{"type": ["integer", "null"]}]},
            ]
        }
    }
    (schema,) = entities(snapshot(doc), "schema")
    fields = [f for f in schema["schema"]["fields"] if f["path"] == "/0"]
    assert len(fields) == 2
    assert fields[0]["path_segments"] == [{"property": "0"}] and fields[0]["required_in_parent"]
    assert fields[1]["path_segments"] == [{"array_index": 0}] and fields[1]["nullable"]
    assert fields[0]["branches"][0]["index"] == 0 and fields[1]["branches"][0]["index"] == 1


def test_channel_identity_selection_reply_and_fields_preserve_meaning():
    doc = contract()
    result = snapshot(doc)
    assert result["status"] == "declared" and not result["issues"]
    channels = entities(result, "channel")
    assert len(channels) == 3 and len({c["pointer"] for c in channels}) == 3
    assert channels[0]["address"] == channels[1]["address"] == "feed/{tenant}"
    assert channels[2]["address_unknown"] and channels[2]["address"] is None
    receives = next(e for e in entities(result, "operation") if e["application_action"] == "receive")
    assert (
        receives["channel"] == "/channels/feed~1a~0b"
        and receives["message_selection"] == "all_channel_messages"
    )
    declared_messages = [r for r in result["relations"] if r["relation"] == "declares_message"]
    assert any(
        r["source"] == "/operations/receive" and r["target"] == "/channels/feed~1a~0b/messages/record"
        for r in declared_messages
    )
    assert not any(r["source"] == "/operations/none" for r in declared_messages)
    (reply,) = entities(result, "reply")
    assert reply["address"]["location"] == "$message.header#/replyTo"
    assert any(
        r["source"] == reply["pointer"] and r["target"] == "/channels/reply/messages/ack"
        for r in declared_messages
    )
    message = next(
        e for e in entities(result, "message") if e["pointer"] == "/channels/feed~1a~0b/messages/record"
    )
    assert message["definition_pointer"] == "/components/messages/Record"
    fields = message["payload_schema"]["fields"]
    assert next(f for f in fields if f["path"] == "/id")["required_in_parent"] is True
    assert next(f for f in fields if f["path"] == "/*")["path_segments"] == [{"property": "*"}]
    assert next(f for f in fields if f["path"] == "/items/*")["path_segments"] == [
        {"property": "items"},
        {"array_items": True},
    ]
    assert "/password" in {f["path"] for f in fields}
    assert json.loads(source_text(result)) == doc


@pytest.mark.parametrize(
    "ref,reason",
    [
        ("#/channels/reply/messages/ack", "reference_outside_selected_definitions"),
        ("https://foreign.test/message.json", "external_or_unsupported_reference"),
        ("#/components/missing", "unresolved_reference"),
        ("#/channels/%GG", "invalid_reference_fragment"),
    ],
)
def test_invalid_selection_is_visible_and_never_becomes_message(ref, reason):
    doc = contract()
    doc["operations"]["receive"]["messages"] = [{"$ref": ref}]
    result = snapshot(doc)
    assert result["status"] == "partial" and reason in {i["reason"] for i in result["issues"]}
    assert not any(
        r["source"] == "/operations/receive" and r["relation"] == "declares_message"
        for r in result["relations"]
    )


def test_v2_application_directions_and_message_alternatives():
    result = snapshot(
        {
            "asyncapi": "2.6.0",
            "info": {},
            "channels": {
                "events/{id}": {
                    "subscribe": {
                        "message": {
                            "oneOf": [{"payload": {"type": "string"}}, {"payload": {"type": "integer"}}]
                        }
                    },
                    "publish": {"message": {"payload": {"type": "boolean"}}},
                }
            },
        }
    )
    assert result["status"] == "declared"
    assert {e["original_action"]: e["application_action"] for e in entities(result, "operation")} == {
        "subscribe": "send",
        "publish": "receive",
    }
    assert len([r for r in result["relations"] if r["relation"] == "alternative_message"]) == 2


def test_recursive_schemas_and_unsupported_formats_keep_channel_and_reason():
    doc = contract()
    doc["components"]["schemas"] = {
        "Node": {"type": "object", "properties": {"child": {"$ref": "#/components/schemas/Node"}}}
    }
    doc["components"]["messages"]["Record"]["payload"] = {"$ref": "#/components/schemas/Node"}
    doc["channels"]["reply"]["messages"]["ack"]["payload"] = {
        "schemaFormat": "application/avro",
        "schema": {"type": "record"},
    }
    result = snapshot(doc)
    assert len(entities(result, "channel")) == 3 and len(entities(result, "operation")) == 2
    assert {"reference_cycle", "unsupported_schema_format"} <= {i["reason"] for i in result["issues"]}


def test_entity_operation_and_field_limits_are_visible():
    doc = contract()
    limited = snapshot(doc, max_entities=2)
    assert len(limited["entities"]) == 2 and limited["status"] == "partial" and limited["entities_omitted"]
    limited = snapshot(doc, max_operations=1)
    assert len(entities(limited, "operation")) == 1 and limited["operations_omitted"] == 1
    doc["components"]["schemas"] = {"wide": {"properties": {str(i): {"type": "string"} for i in range(500)}}}
    limited = snapshot(doc)
    (schema,) = entities(limited, "schema")
    assert schema["schema"]["truncated"] and len(schema["schema"]["fields"]) == 128


def test_traits_retained_without_claiming_effective_schema():
    doc = contract()
    doc["components"]["messages"]["Record"]["traits"] = [
        {"headers": {"properties": {"trace": {"type": "string"}}}}
    ]
    result = snapshot(doc)
    message = next(e for e in entities(result, "message") if e["role"] == "definition")
    assert message["traits"][0]["headers_schema"]["fields"][1]["path"] == "/trace"
    assert result["status"] == "partial" and any(
        i["reason"] == "trait_definitions_retained_without_flattening" for i in result["issues"]
    )


@pytest.mark.parametrize("version", ["4.0.0", "3.1.0-beta", 3, None])
def test_unsupported_version_has_no_rows_or_operations(version):
    doc = contract()
    doc["asyncapi"] = version
    result = snapshot(doc)
    assert result["status"] == "unsupported" and not result["entities"]


def imported(doc=None, text=None):
    d = Discovery(DiscoveryRequest(url=BASE, allow_private=True, delay=0, respect_robots=False))
    text = text if text is not None else json.dumps(doc or contract(), ensure_ascii=False)
    inspect(d, doc or contract(), BASE + "/asyncapi.json", "", text=text)
    return d


@pytest.mark.parametrize("damage", ["source", "projection", "child", "state", "proof", "edge"])
def test_graph_reconstruction_rejects_fabricated_declarations(damage):
    d = imported()
    validate_graph(d.graph)
    document = next(n for n in d.graph.nodes.values() if n.kind == "event_contract")
    child = next(n for n in d.graph.nodes.values() if n.kind == "event_channel")
    if damage == "source":
        document.attributes["event_contract"]["source_base64"] = "e30="
    elif damage == "projection":
        document.attributes["event_contract"]["entities"][0]["protocol"] = "invented"
    elif damage == "child":
        child.attributes["declaration"] = {**child.attributes["declaration"], "address": "invented"}
    elif damage == "state":
        child.state = "validated"
    elif damage == "proof":
        child.evidence_ids = []
    else:
        del d.graph.edges[(document.id, child.id, "declares_channel")]
    with pytest.raises(ValueError, match="[Ee]vent"):
        validate_graph(d.graph)


def test_declared_source_export_is_exact_and_corruption_is_not_overwritten(tmp_path):
    raw = json.dumps(contract(), ensure_ascii=False, indent=2) + "\n"
    d = imported(text=raw)
    report = d.report()
    assert "source_base64" not in report["event_catalog"][0]
    artifacts = write_bundle(report, tmp_path)
    receipt = artifacts["event_document_" + hashlib.sha256(raw.encode()).hexdigest()]
    from pathlib import Path

    path = Path(receipt["path"])
    assert path.read_bytes() == raw.encode() and receipt["bytes"] == len(raw.encode())
    assert path.stat().st_mode & 0o777 == 0o600
    path.unlink()
    write_bundle(report, tmp_path)
    assert path.read_bytes() == raw.encode()
    path.write_text("changed")
    with pytest.raises(ValueError, match="artifact changed"):
        write_bundle(report, tmp_path)
    assert path.read_text() == "changed"


@pytest.mark.parametrize("syntax", ["json", "yaml"])
async def test_http_discovery_follows_service_description_without_using_example_or_server(syntax, tmp_path):
    hits = Counter()
    raw = json.dumps(contract()) if syntax == "json" else yaml.safe_dump(contract(), allow_unicode=True)

    def handler(request):
        hits[request.method + " " + request.url.path] += 1
        if request.url.path == "/":
            return httpx.Response(
                200,
                text=f'<link rel="service-desc" href="/interface.{syntax}"><title>Publisher</title>',
                headers={"content-type": "text/html"},
            )
        if request.url.path == "/interface." + syntax:
            return httpx.Response(200, text=raw, headers={"content-type": "application/" + syntax})
        return httpx.Response(404)

    req = DiscoveryRequest(url=BASE, allow_private=True, respect_robots=False, delay=0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await discover(req, transport=Transport(req, client=client))
    (catalog,) = report["event_catalog"]
    assert len(entities(catalog, "channel")) == 3 and len(entities(catalog, "operation")) == 2
    assert all(op["record_count_observed"] == 0 for op in report["api_catalog"])
    assert (
        not hits["GET /never-connect"]
        and not hits["GET /never-fetch"]
        and not any(k.startswith("POST") for k in hits)
    )
    artifacts = write_bundle(report, tmp_path)
    assert "event-catalog.json" in artifacts and "site-map.html" in artifacts
    assert sum(n["kind"] == "event_channel" for n in report["graph"]["nodes"]) == 3


def test_noncontract_asyncapi_property_remains_regular_data():
    d = imported()
    before = copy.deepcopy(d.report()["event_catalog"])
    node = d.graph.node("data", BASE + "/rows")
    d.inspect_json({"asyncapi": "enabled", "rows": [{"id": 1}, {"id": 2}]}, BASE + "/rows", 0, node)
    assert d.report()["event_catalog"] == before
    assert any(op.record_count_observed == 2 for op in d.catalog.operations.values())


@pytest.mark.parametrize(
    "syntax,media,malformed",
    [
        ("yaml", "application/yaml", False),
        ("yaml", "text/plain", False),
        ("yaml", "application/yaml", True),
        ("json", "application/json", True),
    ],
)
async def test_javascript_get_probe_discovers_declaration_instead_of_generic_collection(
    syntax, media, malformed
):
    from magic_scraper.models import ApiOperation
    from magic_scraper.recipes import compile_operation

    hits = Counter()
    raw = yaml.safe_dump(contract()) if syntax == "yaml" else json.dumps(contract())
    if malformed:
        raw = "asyncapi: 3.1.0\nchannels: [" if syntax == "yaml" else '{"asyncapi": "3.1.0", "channels":'

    def handler(request):
        hits[request.url.path] += 1
        if request.url.path == "/":
            return httpx.Response(
                200,
                text=f'<script>fetch("/interface.{syntax}")</script>',
                headers={"content-type": "text/html"},
            )
        if request.url.path == "/interface." + syntax:
            return httpx.Response(200, text=raw, headers={"content-type": media})
        return httpx.Response(404)

    req = DiscoveryRequest(url=BASE, allow_private=True, respect_robots=False, delay=0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await discover(req, transport=Transport(req, client=client))
    (catalog,) = report["event_catalog"]
    assert catalog["status"] == ("invalid" if malformed else "declared")
    assert len(entities(catalog, "channel")) == (0 if malformed else 3)
    (operation,) = report["api_catalog"]
    assert operation["response_kind"] == "application_state" and operation["record_count_observed"] == 0
    with pytest.raises(ValueError, match="application state"):
        compile_operation(ApiOperation.model_validate(operation))
    assert hits["/interface." + syntax] == 1 and not hits["/never-connect"] and not hits["/never-fetch"]


async def test_explicit_data_resource_with_yaml_suffix_uses_yaml_reader():
    req = DiscoveryRequest(url=BASE, allow_private=True, respect_robots=False, delay=0)
    raw = yaml.safe_dump(contract())
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, text=raw, headers={"content-type": "text/plain"})
        )
    ) as client:
        d = Discovery(req, transport=Transport(req, client=client))
        d.enqueue(BASE + "/interface.yaml", kind="data")
        await d.drain()
        assert len(d.report()["event_catalog"]) == 1 and not d.catalog.operations
