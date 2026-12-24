"""Exercise declaration discovery, retained evidence and checkpoint reuse."""

import hashlib
import json
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
import yaml

from magic_scraper.artifacts import write_bundle
from magic_scraper.browser import import_har, ingest_exchange
from magic_scraper.discovery import Discovery, discover
from magic_scraper.explore import ExploreRequest, explore
from magic_scraper.frontier import crawl_resources
from magic_scraper.frontier_spec import FrontierRequest
from magic_scraper.models import ApiOperation, DiscoveryRequest
from magic_scraper.openapi_contracts import inspect, validate_graph
from magic_scraper.recipes import compile_operation
from magic_scraper.transport import Transport

BASE = "https://publisher.test"


def document(base=BASE):
    raw = (Path(__file__).parent / "fixtures/openapi-event-links.json").read_text()
    return json.loads(raw.replace(BASE, base))


def verify_catalog(report):
    (catalog,) = report["openapi_catalog"]
    assert catalog["status"] == "declared"
    assert sum(e["kind"] == "operation" for e in catalog["entities"]) == 5
    assert sum(e["kind"] == "webhook" for e in catalog["entities"]) == 1
    assert sum(e["kind"] == "callback" for e in catalog["entities"]) == 1
    (link,) = [e for e in catalog["entities"] if e["kind"] == "response_link"]
    assert link["target_operation"] == "/paths/~1files~1{name}/get"
    assert all(op["record_count_observed"] == 0 for op in report["api_catalog"])
    assert "source_base64" not in catalog
    return catalog


@pytest.mark.parametrize(
    "syntax,via_script", [("json", False), ("yaml", False), ("json", True), ("yaml", True)]
)
async def test_http_and_javascript_discovery_retain_interfaces_without_executing_callbacks(
    syntax, via_script
):
    hits = Counter()
    raw = json.dumps(document()) if syntax == "json" else yaml.safe_dump(document())

    def handler(request):
        hits[request.method + " " + request.url.path] += 1
        if request.url.path == "/":
            html = (
                f'<script>fetch("/interface.{syntax}")</script>'
                if via_script
                else f'<link rel="service-desc" href="/interface.{syntax}">'
            )
            return httpx.Response(200, text=html, headers={"content-type": "text/html"})
        if request.url.path == "/interface." + syntax:
            return httpx.Response(200, text=raw, headers={"content-type": "application/" + syntax})
        return httpx.Response(404)

    req = DiscoveryRequest(url=BASE, allow_private=True, respect_robots=False, delay=0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await discover(req, transport=Transport(req, client=client))
    verify_catalog(report)
    assert hits["GET /interface." + syntax] == 1
    assert not any(k.startswith("POST") or "/api/" in k or "/downloads/" in k for k in hits)
    if via_script:
        (operation,) = [op for op in report["api_catalog"] if "/interface." in op["url"]]
        assert operation["response_kind"] == "application_state"
        with pytest.raises(ValueError, match="application state"):
            compile_operation(ApiOperation.model_validate(operation))


async def test_redirected_javascript_document_resolves_relative_servers_against_final_url():
    doc = document()
    doc["paths"]["/files/{name}"]["get"]["servers"] = [{"url": "./downloads"}]
    raw = yaml.safe_dump(doc)

    def handler(request):
        if request.url.path == "/":
            return httpx.Response(
                200, text='<script>fetch("/old.yaml")</script>', headers={"content-type": "text/html"}
            )
        if request.url.path == "/old.yaml":
            return httpx.Response(302, headers={"location": "/docs/openapi.yaml"})
        if request.url.path == "/docs/openapi.yaml":
            return httpx.Response(200, text=raw, headers={"content-type": "application/yaml"})
        return httpx.Response(404)

    req = DiscoveryRequest(url=BASE, allow_private=True, respect_robots=False, delay=0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await discover(req, transport=Transport(req, client=client))
    catalog = verify_catalog(report)
    assert catalog["source_url"] == BASE + "/docs/openapi.yaml"
    op = next(e for e in catalog["entities"] if e.get("operationId") == "downloadFile")
    assert op["callable_candidates"][0]["url"] == BASE + "/docs/downloads/files/{name}"


@pytest.mark.parametrize(
    "syntax,raw",
    [
        ("json", '{"openapi":"3.1.1","paths":'),
        ("json", '{"openapi":"3.1.1","paths":{},"paths":{}}'),
        ("yaml", "openapi: 3.1.1\npaths: [missing"),
        ("yaml", "openapi: 3.1.1\npaths: &cycle [*cycle]"),
    ],
)
def test_malformed_capture_is_metadata_and_never_records(syntax, raw):
    d = Discovery(DiscoveryRequest(url=BASE, allow_private=True))
    ingest_exchange(d, BASE + "/interface", "GET", 200, raw, content_type="application/" + syntax)
    (catalog,) = d.report()["openapi_catalog"]
    assert catalog["status"] == "invalid" and not catalog["entities"]
    (op,) = d.catalog.operations.values()
    assert op.response_kind == "application_state" and op.record_count_observed == 0
    assert "OpenAPI" in op.reason
    validate_graph(d.graph)


@pytest.mark.parametrize("syntax", ["json", "yaml"])
def test_har_import_projects_interfaces_without_network(tmp_path, syntax):
    raw = json.dumps(document()) if syntax == "json" else yaml.safe_dump(document())
    path = tmp_path / "recording.har"
    path.write_text(
        json.dumps(
            {
                "log": {
                    "entries": [
                        {
                            "request": {"url": BASE + "/contract." + syntax, "method": "GET"},
                            "response": {
                                "status": 200,
                                "content": {"mimeType": "application/" + syntax, "text": raw},
                            },
                        }
                    ]
                }
            }
        )
    )
    d = Discovery(DiscoveryRequest(url=BASE, allow_private=True))
    import_har(d, path)
    verify_catalog(d.report())
    validate_graph(d.graph)


def test_yaml_filename_with_plain_text_media_is_a_declaration():
    d = Discovery(DiscoveryRequest(url=BASE, allow_private=True))
    ingest_exchange(
        d,
        BASE + "/contract.yaml?version=1",
        "GET",
        200,
        yaml.safe_dump(document()),
        content_type="text/plain",
    )
    verify_catalog(d.report())
    (op,) = [op for op in d.catalog.operations.values() if "contract.yaml" in op.url]
    assert op.response_kind == "application_state"


def imported():
    d = Discovery(DiscoveryRequest(url=BASE, allow_private=True))
    inspect(d, document(), BASE + "/openapi.json", "")
    return d


@pytest.mark.parametrize("damage", ["source", "projection", "child", "state", "proof", "edge"])
def test_modified_graph_fails_source_reconstruction(damage):
    d = imported()
    validate_graph(d.graph)
    doc = next(n for n in d.graph.nodes.values() if n.kind == "openapi_contract")
    child = next(n for n in d.graph.nodes.values() if n.kind == "openapi_operation")
    if damage == "source":
        doc.attributes["openapi_contract"]["source_base64"] = "e30="
    elif damage == "projection":
        doc.attributes["openapi_contract"]["entities"][0]["address"] = "invented"
    elif damage == "child":
        child.attributes["declaration"] = {**child.attributes["declaration"], "address": "invented"}
    elif damage == "state":
        child.state = "validated"
    elif damage == "proof":
        child.evidence_ids = []
    else:
        del d.graph.edges[(doc.id, child.id, "declares_operation")]
    with pytest.raises(ValueError, match="OpenAPI"):
        validate_graph(d.graph)


def test_bundle_exports_exact_source_and_rejects_changed_files(tmp_path):
    d = imported()
    report = d.report()
    raw = json.dumps(document(), ensure_ascii=False, allow_nan=False)
    artifacts = write_bundle(report, tmp_path)
    assert "openapi-catalog.json" in artifacts
    receipt = artifacts["openapi_document_" + hashlib.sha256(raw.encode()).hexdigest()]
    path = Path(receipt["path"])
    assert path.read_bytes() == raw.encode() and path.stat().st_mode & 0o777 == 0o600
    path.unlink()
    write_bundle(report, tmp_path)
    assert path.read_bytes() == raw.encode()
    path.write_text("changed")
    with pytest.raises(ValueError, match="artifact changed"):
        write_bundle(report, tmp_path)
    assert path.read_text() == "changed"


async def test_ordinary_concrete_get_is_probed_and_compiles_to_collection():
    hits = Counter()
    doc = {
        "openapi": "3.1.1",
        "info": {"title": "Rows", "version": "1"},
        "servers": [{"url": "/api"}],
        "paths": {
            "/items": {"get": {"operationId": "listItems", "responses": {"200": {"description": "Rows"}}}},
            "/subscribe": {"post": {"responses": {"200": {"description": "Created"}}}},
        },
    }

    def handler(request):
        hits[request.method + " " + request.url.path] += 1
        if request.url.path == "/openapi.json":
            return httpx.Response(200, json=doc)
        if request.url.path == "/api/items":
            return httpx.Response(200, json={"items": [{"id": 1}, {"id": 2}]})
        return httpx.Response(404)

    req = DiscoveryRequest(url=BASE, allow_private=True, respect_robots=False, delay=0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await discover(req, transport=Transport(req, client=client))
    op = next(row for row in report["api_catalog"] if row["url"] == BASE + "/api/items")
    assert op["record_count_observed"] == 2 and op["state"] == "validated"
    assert op["request_shape"]["openapi_contracts"][0]["operation_pointer"] == "/paths/~1items/get"
    recipe = compile_operation(ApiOperation.model_validate(op))
    assert recipe is not None and hits["GET /api/items"] == 1
    assert not any(k.startswith("POST") for k in hits)


@pytest.mark.parametrize("first", ["openapi", "asyncapi"])
def test_declared_operation_budget_is_shared_with_event_documents(first):
    from magic_scraper.api_declarations import inspect as inspect_any
    from magic_scraper.event_contracts import validate_graph as validate_events

    d = Discovery(DiscoveryRequest(url=BASE, max_operations=1, allow_private=True))
    event = {
        "asyncapi": "3.1.0",
        "info": {},
        "channels": {"items": {"address": "items"}},
        "operations": {"receive": {"action": "receive", "channel": {"$ref": "#/channels/items"}}},
    }
    docs = {"openapi": document(), "asyncapi": event}
    for kind in [first, "asyncapi" if first == "openapi" else "openapi"]:
        inspect_any(d, docs[kind], BASE + "/" + kind + ".json", "")
    report = d.report()
    catalogs = report["openapi_catalog"] + report["event_catalog"]
    assert sum(e["kind"] == "operation" for c in catalogs for e in c["entities"]) == 1
    validate_graph(d.graph)
    validate_events(d.graph)


def test_openapi_named_data_field_does_not_hide_dataset_records():
    d = Discovery(DiscoveryRequest(url=BASE, allow_private=True))
    body = {"openapi": "enabled", "rows": [{"id": 1}, {"id": 2}]}
    ingest_exchange(d, BASE + "/rows", "GET", 200, json.dumps(body), content_type="application/json")
    assert "openapi_catalog" not in d.report()
    (op,) = d.catalog.operations.values()
    assert op.record_count_observed == 2
    d = Discovery(DiscoveryRequest(url=BASE, allow_private=True))
    parent = d.graph.node("data", BASE + "/rows")
    d.inspect_json(body, BASE + "/rows", 0, parent)
    assert "openapi_catalog" not in d.report()
    (op,) = d.catalog.operations.values()
    assert op.record_count_observed == 2


def test_supported_swagger_static_discovery_keeps_legacy_operation_paths():
    d = Discovery(DiscoveryRequest(url=BASE, allow_private=True))
    parent = d.graph.node("data", BASE + "/swagger.json")
    d.inspect_json(
        {
            "swagger": "2.0",
            "host": "publisher.test",
            "schemes": ["https"],
            "basePath": "/legacy",
            "paths": {"/items": {"get": {"operationId": "listItems"}}},
        },
        BASE + "/swagger.json",
        0,
        parent,
    )
    (op,) = d.catalog.operations.values()
    assert op.url == BASE + "/legacy/items" and op.method == "GET"
    assert "openapi_catalog" not in d.report()


@pytest.fixture
def site():
    hits, documents = Counter(), {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path = urlsplit(self.path).path
            hits["GET " + path] += 1
            status, media, body = 200, "text/html", ""
            if path == "/":
                body = '<title>API discovery</title><link rel="service-desc" href="/contract.yaml">'
            elif path in documents:
                media, body = documents[path]
            elif path.startswith("/browser-"):
                syntax = path.rsplit("-", 1)[-1]
                body = (
                    '<title>Runtime API</title><div id="r"></div><script>fetch("/contract.'
                    + syntax
                    + '").then(r=>r.text()).then(t=>document.querySelector("#r").textContent="Loaded "+t.length)</script>'
                )
            else:
                status = 404
            raw = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", media)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            hits["POST " + self.path] += 1
            self.send_response(405)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    base = f"http://127.0.0.1:{server.server_port}"
    documents["/contract.json"] = ("application/json", json.dumps(document(base)))
    documents["/contract.yaml"] = ("application/vnd.oai.openapi+yaml", yaml.safe_dump(document(base)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield base, hits, documents
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def browser_policy(url):
    return ExploreRequest(
        url=url,
        browser="chromium",
        allow_private=True,
        respect_robots=False,
        delay=0,
        timeout=3,
        settle_timeout=0.2,
        max_states=2,
        max_actions=0,
        max_action_depth=0,
        max_seconds=30,
        max_requests=30,
        static_discovery=False,
    )


@pytest.mark.parametrize("syntax", ["json", "yaml"])
async def test_browser_capture_and_completed_replay(site, tmp_path, monkeypatch, syntax):
    base, hits, documents = site
    req = browser_policy(base + "/browser-" + syntax)
    _, report = await explore(req, tmp_path)
    catalog = verify_catalog(report)
    assert hits["GET /contract." + syntax] == 1
    (path,) = (tmp_path / "openapi-documents").iterdir()
    assert path.read_text() == documents["/contract." + syntax][1]
    before = dict(hits)

    async def forbidden(*args):
        raise AssertionError("Completed reuse must not launch a browser")

    monkeypatch.setattr("magic_scraper.browser_runtime.BrowserRuntime.__aenter__", forbidden)
    again, replay = await explore(req, tmp_path)
    assert again["metrics"]["requests"] == 0 and dict(hits) == before
    assert verify_catalog(replay) == catalog
    assert not any(k.startswith("POST") for k in hits)


@pytest.mark.parametrize("entry", ["capture", "explore"])
async def test_browser_yaml_filename_with_plain_media_is_recognized(site, tmp_path, entry):
    base, hits, documents = site
    _, body = documents["/contract.yaml"]
    documents["/contract.yaml"] = ("text/plain", body)
    if entry == "explore":
        _, report = await explore(browser_policy(base + "/browser-yaml"), tmp_path)
    else:
        from magic_scraper.browser import chromium_capture

        d = Discovery(DiscoveryRequest(url=base, allow_private=True, respect_robots=False, delay=0))
        await chromium_capture(d, base + "/browser-yaml")
        report = d.report()
    verify_catalog(report)
    assert hits["GET /contract.yaml"] == 1


async def test_frontier_exports_and_reuses_saved_declarations(site, tmp_path):
    base, hits, documents = site
    req = FrontierRequest(
        url=base,
        allow_private=True,
        respect_robots=False,
        delay=0,
        recover_links=False,
        conventional_documents=False,
    )
    result = await crawl_resources(req, tmp_path)
    assert result["frontier_exhausted"]
    catalog = json.loads((tmp_path / "openapi-catalog.json").read_text())
    assert len(catalog) == 1 and catalog[0]["status"] == "declared"
    (source,) = (tmp_path / "openapi-documents").iterdir()
    assert source.read_text() == documents["/contract.yaml"][1]
    before = dict(hits)
    again = await crawl_resources(req, tmp_path)
    assert again["metrics"]["requests"] == 0 and dict(hits) == before
    assert json.loads((tmp_path / "openapi-catalog.json").read_text()) == catalog
    assert not any(k.startswith("POST") for k in hits)
