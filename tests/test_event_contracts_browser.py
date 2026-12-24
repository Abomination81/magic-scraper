"""Real HTTP/browser capture and durable event-declaration reuse."""

import json
import sqlite3
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest
import yaml

from magic_scraper.browser import import_har
from magic_scraper.discovery import Discovery
from magic_scraper.explore import explore
from magic_scraper.frontier import crawl_resources
from magic_scraper.frontier_spec import FrontierRequest
from magic_scraper.models import DiscoveryRequest
from test_event_capture import policy
from test_event_contracts import contract, entities


@pytest.fixture
def contract_site():
    hits, documents = Counter(), {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path = urlsplit(self.path).path
            hits["GET " + path] += 1
            status, media, body = 200, "text/html", ""
            if path == "/":
                body = '<title>Publisher</title><link rel="service-desc" href="/contract.yaml">'
            elif path in documents:
                media, body = documents[path]
            elif path.startswith("/browser-"):
                kind = path.rsplit("-", 1)[-1]
                body = (
                    '<title>Runtime interface</title><div id="result"></div><script>fetch("/contract.'
                    + kind
                    + '").then(r=>r.text()).then(t=>document.querySelector("#result").textContent="Loaded "+t.length)</script>'
                )
            else:
                status = 404
            encoded = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", media)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_POST(self):
            hits["POST " + self.path] += 1
            self.send_response(405)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    base = f"http://127.0.0.1:{server.server_port}"
    doc = contract(base)
    documents["/contract.json"] = ("application/json", json.dumps(doc, ensure_ascii=False))
    documents["/contract.yaml"] = (
        "application/vnd.aai.asyncapi+yaml",
        yaml.safe_dump(doc, allow_unicode=True),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield base, hits, documents
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize("syntax", ["json", "yaml"])
async def test_browser_discovers_contract_and_replays_without_starting_browser(
    contract_site, tmp_path, monkeypatch, syntax
):
    base, hits, documents = contract_site
    req = policy(base + "/browser-" + syntax)
    result, report = await explore(req, tmp_path)
    (catalog,) = report["event_catalog"]
    assert len(entities(catalog, "channel")) == 3 and len(entities(catalog, "operation")) == 2
    assert hits["GET /contract." + syntax] == 1
    (operation,) = report["api_catalog"]
    assert operation["response_kind"] == "application_state" and operation["record_count_observed"] == 0
    from magic_scraper.models import ApiOperation
    from magic_scraper.recipes import compile_operation

    with pytest.raises(ValueError, match="application state"):
        compile_operation(ApiOperation.model_validate(operation))
    assert not hits["GET /never-connect"] and not hits["GET /never-fetch"]
    (path,) = (tmp_path / "event-documents").iterdir()
    assert path.read_text() == documents["/contract." + syntax][1]
    before = dict(hits)

    async def forbidden(*args):
        raise AssertionError("Completed event-document reuse must not launch a browser")

    monkeypatch.setattr("magic_scraper.browser_runtime.BrowserRuntime.__aenter__", forbidden)
    again, replay = await explore(req, tmp_path)
    assert again["metrics"]["requests"] == 0 and dict(hits) == before
    assert replay["event_catalog"] == report["event_catalog"]
    assert path.read_text() == documents["/contract." + syntax][1]


async def test_json_document_navigation_is_catalogued(contract_site, tmp_path):
    base, _, _ = contract_site
    _, report = await explore(policy(base + "/contract.json"), tmp_path)
    assert len(report["event_catalog"]) == 1 and not report["api_catalog"]


@pytest.mark.parametrize("syntax", ["json", "yaml"])
def test_har_ingestion_keeps_declared_documents_out_of_records(contract_site, tmp_path, syntax):
    base, hits, documents = contract_site
    media, body = documents["/contract." + syntax]
    path = tmp_path / "recording.har"
    path.write_text(
        json.dumps(
            {
                "log": {
                    "entries": [
                        {
                            "request": {"url": base + "/contract." + syntax, "method": "GET"},
                            "response": {"status": 200, "content": {"mimeType": media, "text": body}},
                        }
                    ]
                }
            }
        )
    )
    d = Discovery(DiscoveryRequest(url=base, allow_private=True))
    import_har(d, path)
    assert len(d.report()["event_catalog"]) == 1 and not hits
    (operation,) = d.catalog.operations.values()
    assert operation.response_kind == "application_state" and operation.record_count_observed == 0


async def test_frontier_exports_contracts_and_reuses_completed_checkpoint(contract_site, tmp_path):
    base, hits, documents = contract_site
    req = FrontierRequest(
        url=base,
        allow_private=True,
        respect_robots=False,
        delay=0,
        recover_links=False,
        conventional_documents=False,
    )
    first = await crawl_resources(req, tmp_path)
    assert first["frontier_exhausted"]
    catalog = json.loads((tmp_path / "event-catalog.json").read_text())
    assert len(catalog) == 1 and len(entities(catalog[0], "channel")) == 3
    (source,) = (tmp_path / "event-documents").iterdir()
    assert source.read_text() == documents["/contract.yaml"][1]
    before = dict(hits)
    again = await crawl_resources(req, tmp_path)
    assert again["metrics"]["requests"] == 0 and dict(hits) == before
    assert not hits["GET /never-connect"] and not hits["GET /never-fetch"]
    assert json.loads((tmp_path / "event-catalog.json").read_text()) == catalog


@pytest.mark.parametrize("damage", ["projection", "child"])
async def test_resealed_frontier_damage_fails_before_network(contract_site, tmp_path, monkeypatch, damage):
    from magic_scraper.frontier_store import FrontierStore

    base, hits, _ = contract_site
    req = FrontierRequest(
        url=base,
        allow_private=True,
        respect_robots=False,
        delay=0,
        recover_links=False,
        conventional_documents=False,
    )
    await crawl_resources(req, tmp_path)
    store = FrontierStore(tmp_path, req)
    try:
        kind = "event_contract" if damage == "projection" else "event_channel"
        node = next(row for row in store.rows("node") if row["kind"] == kind)
        if damage == "projection":
            node["attributes"]["event_contract"]["entities"][0]["protocol"] = "invented"
        else:
            node["attributes"]["declaration"]["address"] = "invented"
        with store.transaction():
            store.put("node", node["id"], node)
    finally:
        store.close()
    before = dict(hits)

    async def forbidden(*args, **kwargs):
        raise AssertionError("Corrupt contract must fail before HTTP")

    monkeypatch.setattr("magic_scraper.transport.Transport.get", forbidden)
    with pytest.raises(ValueError, match="Event contract"):
        await crawl_resources(req, tmp_path)
    assert dict(hits) == before


@pytest.mark.parametrize("damage", ["source", "projection", "child"])
async def test_resealed_ui_projection_damage_fails_before_browser(
    contract_site, tmp_path, monkeypatch, damage
):
    from magic_scraper.batch_spec import digest
    from magic_scraper.recipes import canonical
    from magic_scraper.ui_checkpoint import manifest

    base, hits, _ = contract_site
    req = policy(base + "/browser-yaml")
    await explore(req, tmp_path)
    with sqlite3.connect(tmp_path / "ui.sqlite3") as db:
        kind = "event_channel" if damage == "child" else "event_contract"
        key, row = next(
            (key, json.loads(raw))
            for key, raw in db.execute("SELECT key,body FROM entries WHERE kind='node'")
            if json.loads(raw)["kind"] == kind
        )
        if damage == "source":
            row["attributes"]["event_contract"]["source_base64"] = "e30="
        elif damage == "projection":
            row["attributes"]["event_contract"]["entities"][0]["protocol"] = "invented"
        else:
            row["attributes"]["declaration"]["address"] = "invented"
        raw = canonical(row)
        db.execute(
            "UPDATE entries SET body=?,hash=?,bytes=? WHERE kind='node' AND key=?",
            (raw, digest(raw), len(raw.encode()), key),
        )
        marks = {
            (kind, key): (hashed, size)
            for kind, key, hashed, size in db.execute("SELECT kind,key,hash,bytes FROM entries")
        }
        db.execute("UPDATE meta SET value=? WHERE key='manifest'", (canonical(manifest(marks)),))
        db.execute(
            "UPDATE meta SET value=? WHERE key='bytes'", (canonical(sum(v[1] for v in marks.values())),)
        )
    before = dict(hits)

    async def forbidden(*args):
        raise AssertionError("Corrupt event declaration must fail before browser startup")

    monkeypatch.setattr("magic_scraper.browser_runtime.BrowserRuntime.__aenter__", forbidden)
    with pytest.raises(ValueError, match="[Ee]vent contract"):
        await explore(req, tmp_path)
    assert dict(hits) == before
