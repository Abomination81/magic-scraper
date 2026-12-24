import json
from collections import Counter
from pathlib import Path

import httpx
import pytest

from magic_scraper.acquisition import acquire_site
from magic_scraper.acquisition_spec import AcquisitionRequest
from magic_scraper.browser import ingest_exchange, import_har
from magic_scraper.discovery import Discovery, discover
from magic_scraper.frontier import crawl_resources
from magic_scraper.frontier_spec import FrontierRequest
from magic_scraper.models import DiscoveryRequest
from magic_scraper.openapi_contracts import inspect, validate_graph
from magic_scraper.openapi_exchange_state import load, path_for
from magic_scraper.openapi_links import validate_node
from magic_scraper.transport import Transport

BASE = "https://publisher.test"
FILE = BASE + "/downloads/files/catalog.csv"


@pytest.fixture
def fixture():
    return json.loads((Path(__file__).parent / "fixtures/response-link.json").read_text())


class Bytes(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"id,name\n1,Example\n"


def serve(fixture, hits):
    def handle(req):
        hits[req.method + " " + req.url.path] += 1
        if req.url.path == "/":
            return httpx.Response(200, text=fixture["html"], headers={"content-type": "text/html"})
        if req.url.path == "/schema.json":
            return httpx.Response(200, json=fixture["document"])
        if req.url.path == "/api/exports/7":
            return httpx.Response(200, json=fixture["observed_response"])
        if req.url.path == "/downloads/files/catalog.csv":
            return httpx.Response(
                200, stream=Bytes(), headers={"content-type": "text/csv", "content-length": "18"}
            )
        return httpx.Response(404)

    return handle


def policy(tmp_path, **kwargs):
    return DiscoveryRequest(
        url=BASE,
        allow_private=True,
        respect_robots=False,
        delay=0,
        requests_dir=str(tmp_path / "private"),
        **kwargs,
    )


def frontier_policy(tmp_path, **kwargs):
    return FrontierRequest(
        **policy(tmp_path).model_dump(), conventional_documents=False, recover_links=False, **kwargs
    )


def bindings(report):
    return [n for n in report["graph"]["nodes"] if n["kind"] == "openapi_link_binding"]


async def test_observed_response_adds_download_with_traceable_link(fixture, tmp_path):
    hits = Counter()
    req = policy(tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve(fixture, hits))) as client:
        result = await discover(req, transport=Transport(req, client=client))
    (binding,) = bindings(result)
    assert binding["attributes"]["result"]["urls"] == [FILE]
    assert any(n["url"] == FILE and n["kind"] == "download" for n in result["graph"]["nodes"])
    assert any(
        e["source"] == binding["id"] and e["relation"] == "resolves_to" for e in result["graph"]["edges"]
    )
    assert hits["GET /api/exports/7"] == 1
    assert not any(k.startswith("POST") for k in hits)
    assert '"filename": "catalog.csv"' not in json.dumps(result)


@pytest.mark.parametrize("order", ["response_first", "contract_first"])
def test_browser_and_late_description_join_without_network(fixture, tmp_path, order):
    d = Discovery(policy(tmp_path))

    def response():
        ingest_exchange(d, BASE + "/api/exports/7", "GET", 200, json.dumps(fixture["observed_response"]))

    def contract():
        inspect(d, fixture["document"], BASE + "/schema.json", "")

    for action in [response, contract] if order == "response_first" else [contract, response]:
        action()
    result = d.report()
    assert len(bindings(result)) == 1 and bindings(result)[0]["attributes"]["resolved"]
    validate_graph(d.graph)
    for node in d.graph.nodes.values():
        validate_node(node.model_dump(), d.request.requests_dir)
    assert d.transport.requests == 0


def test_har_preserves_duplicate_response_headers_as_unresolved(fixture, tmp_path):
    doc = fixture["document"]
    doc["components"]["pathItems"]["Export"]["get"]["responses"]["200"]["links"]["download"]["parameters"][
        "name"
    ] = "$response.header.X-File"
    entries = [
        {
            "request": {"url": BASE + "/api/exports/7", "method": "GET"},
            "response": {
                "status": 200,
                "headers": [
                    {"name": "X-File", "value": "first.csv"},
                    {"name": "x-file", "value": "second.csv"},
                ],
                "content": {"mimeType": "application/json", "text": "{}"},
            },
        },
        {
            "request": {"url": BASE + "/schema.json", "method": "GET"},
            "response": {"status": 200, "content": {"mimeType": "application/json", "text": json.dumps(doc)}},
        },
    ]
    path = tmp_path / "input.har"
    path.write_text(json.dumps({"log": {"entries": entries}}))
    d = Discovery(policy(tmp_path))
    import_har(d, path)
    (binding,) = bindings(d.report())
    assert not binding["attributes"]["resolved"]
    assert binding["attributes"]["reason"] == "required_link_value_unresolved:ambiguous_header_value"
    assert d.transport.requests == 0


async def test_frontier_joins_across_resources_and_completed_replay_is_offline(
    fixture, tmp_path, monkeypatch
):
    hits = Counter()
    req = frontier_policy(tmp_path, max_resources_per_run=1)
    output = tmp_path / "frontier"
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve(fixture, hits))) as client:
        for _ in range(10):
            result = await crawl_resources(req, output, client=client)
            if result["frontier_exhausted"]:
                break
        else:
            pytest.fail("Frontier failed to finish")
        graph = json.loads((output / "site-graph.json").read_text())
        assert any(n["url"] == FILE and n["kind"] == "download" for n in graph["nodes"])
        before = dict(hits)

        async def forbidden(*args, **kwargs):
            raise AssertionError("Completed replay attempted HTTP")

        monkeypatch.setattr(Transport, "get", forbidden)
        replay = await crawl_resources(req, output, client=client)
        assert replay["metrics"]["requests"] == 0 and dict(hits) == before


async def test_acquisition_downloads_linked_csv_and_emits_record(fixture, tmp_path):
    hits = Counter()
    request = AcquisitionRequest(
        discovery=frontier_policy(tmp_path),
        delimited={"header": "first_row"},
        downloads={"delay": 0},
        harvest={"delay": 0},
    )
    output = tmp_path / "acquisition"
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve(fixture, hits))) as client:
        for _ in range(10):
            result = await acquire_site(request, output, client=client)
            if result["pipeline_exhausted"]:
                break
        else:
            pytest.fail("Acquisition failed to finish")
        assert hits["GET /downloads/files/catalog.csv"] >= 1
        records = [
            json.loads(line) for p in output.rglob("records.jsonl") for line in p.read_text().splitlines()
        ]
        assert len(records) == 1 and records[0]["values"] == ["1", "Example"], records
        before = dict(hits)
        replay = await acquire_site(request, output, client=client)
        assert replay["requests_this_run"] == replay["stages_this_run"] == 0 and dict(hits) == before


def test_private_evidence_removes_credentials_and_rejects_changed_bytes(fixture, tmp_path):
    d = Discovery(policy(tmp_path))
    body = {
        "filename": "catalog.csv",
        "token": "do-not-retain",
        "items": ["https://publisher.test/data?secret=hidden", 0, False, None],
    }
    ingest_exchange(d, BASE + "/api/exports/7", "GET", 200, json.dumps(body))
    (node,) = [n for n in d.graph.nodes.values() if n.kind == "openapi_exchange"]
    ref = node.attributes["exchange_ref"]
    path = path_for(ref, d.request.requests_dir)
    assert path.stat().st_mode & 0o777 == 0o600
    assert "do-not-retain" not in path.read_text() and "secret=hidden" not in path.read_text()
    saved = load(ref, d.request.requests_dir)
    assert saved["exclusions"]["response"] == ["/token", "/items/0"]
    assert json.loads(saved["bodies"]["response"])["items"] == [None, 0, False, None]
    inspect(d, fixture["document"], BASE + "/schema.json", "")
    assert bindings(d.report())[0]["attributes"]["resolved"]
    path.write_text(path.read_text().replace("catalog.csv", "changed.csv"))
    with pytest.raises(ValueError, match="integrity_failed"):
        validate_node(node.model_dump(), d.request.requests_dir)
