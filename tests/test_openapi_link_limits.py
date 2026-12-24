from collections import Counter

import httpx
import pytest

from magic_scraper.browser import ingest_exchange
from magic_scraper.discovery import Discovery, discover
from magic_scraper.frontier import crawl_resources
from magic_scraper.frontier_store import FrontierStore
from magic_scraper.openapi_contracts import inspect
from magic_scraper.openapi_expressions import Exchange, evaluate
from magic_scraper.transport import Transport
from test_openapi_link_discovery import (
    BASE,
    fixture as fixture_source,
    policy,
    frontier_policy,
    serve,
    bindings,
)


@pytest.fixture
def fixture():
    return fixture_source.__wrapped__()


@pytest.mark.parametrize(
    "expression", ["$response.body#/password", "$response.body", "prefix-{$response.body}", "$url"]
)
def test_credentials_cannot_be_rebound_into_an_innocently_named_parameter(expression):
    exchange = Exchange(BASE + "/data?token=private", "GET", 200, response_body={"password": "private"})
    assert not evaluate(expression, exchange).found


def test_redacted_array_item_remains_unavailable_instead_of_becoming_null():
    exchange = Exchange(
        BASE,
        "GET",
        200,
        response_body={"items": [None, None, False]},
        body_exclusions={"response": ["/items/0"]},
    )
    assert not evaluate("$response.body#/items/0", exchange).found
    assert not evaluate("$response.body#/items", exchange).found
    assert evaluate("$response.body#/items/1", exchange).value is None
    assert evaluate("$response.body#/items/2", exchange).value is False


async def test_link_chain_obeys_depth_budget_in_dynamic_probe_loop(tmp_path):
    doc = {
        "openapi": "3.1.1",
        "info": {"title": "Chain", "version": "1"},
        "paths": {
            "/items/{id}": {
                "get": {
                    "operationId": "item",
                    "parameters": [{"name": "id", "in": "path", "required": True}],
                    "responses": {
                        "200": {
                            "description": "Next",
                            "links": {
                                "next": {"operationId": "item", "parameters": {"id": "$response.body#/next"}}
                            },
                        }
                    },
                }
            }
        },
    }
    hits = Counter()

    def handle(req):
        hits[req.url.path] += 1
        if req.url.path == "/":
            return httpx.Response(
                200, text='<script>fetch("/items/0")</script>', headers={"content-type": "text/html"}
            )
        if req.url.path == "/openapi.json":
            return httpx.Response(200, json=doc)
        if req.url.path.startswith("/items/"):
            return httpx.Response(200, json={"next": int(req.url.path.rsplit("/", 1)[-1]) + 1})
        return httpx.Response(404)

    req = policy(tmp_path, max_depth=2)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        report = await discover(req, transport=Transport(req, client=client))
    assert hits["/items/0"] == hits["/items/1"] == hits["/items/2"] == 1
    assert hits["/items/3"] == 0
    assert any(d["reason"] == "openapi_link_depth_limit" for d in report["deferred"])


@pytest.mark.parametrize("probe", [True, False])
def test_new_path_respects_probe_switch(fixture, tmp_path, probe):
    d = Discovery(policy(tmp_path, probe_apis=probe))
    inspect(d, fixture["document"], BASE + "/schema.json", "")
    ingest_exchange(d, BASE + "/api/exports/7", "GET", 200, '{"filename":"data.json"}')
    assert bindings(d.report())[0]["attributes"]["resolved"]
    assert bool(d.queue) is probe


async def test_duplicate_http_headers_remain_ambiguous(fixture, tmp_path):
    doc = fixture["document"]
    doc["components"]["pathItems"]["Export"]["get"]["responses"]["200"]["links"]["download"]["parameters"][
        "name"
    ] = "$response.header.X-File"
    hits = Counter()
    normal = serve(fixture, hits)

    def handle(req):
        if req.url.path == "/api/exports/7":
            return httpx.Response(200, json={}, headers=[("X-File", "one.csv"), ("X-File", "two.csv")])
        return normal(req)

    req = policy(tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        report = await discover(req, transport=Transport(req, client=client))
    assert bindings(report)[0]["attributes"]["reason"].endswith("ambiguous_header_value")
    assert not any("/downloads/" in key for key in hits)


@pytest.mark.parametrize("damage", ["binding", "summary", "private_source"])
async def test_resealed_evidence_damage_fails_before_network(fixture, tmp_path, monkeypatch, damage):
    hits = Counter()
    req = frontier_policy(tmp_path)
    out = tmp_path / "frontier"
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve(fixture, hits))) as client:
        await crawl_resources(req, out, client=client)
        store = FrontierStore(out, req)
        try:
            kind = "openapi_link_binding" if damage == "binding" else "openapi_exchange"
            node = next(n for n in store.rows("node") if n["kind"] == kind)
            if damage == "private_source":
                from magic_scraper.openapi_exchange_state import path_for

                path_for(node["attributes"]["exchange_ref"], req.requests_dir).unlink()
            else:
                if damage == "binding":
                    node["attributes"]["result"]["urls"] = [BASE + "/invented.csv"]
                else:
                    node["attributes"]["exchange_summary"]["status"] = 201
                with store.transaction():
                    store.put("node", node["id"], node)
        finally:
            store.close()

        async def forbidden(*args, **kwargs):
            raise AssertionError("Corrupt evidence attempted network")

        monkeypatch.setattr(Transport, "get", forbidden)
        with pytest.raises(ValueError, match="OpenAPI|exchange_evidence"):
            await crawl_resources(req, out, client=client)
