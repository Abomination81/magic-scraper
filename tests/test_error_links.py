"""Missing-resource Links discover candidates; identity gates decide recovery."""

import json
from collections import Counter

import httpx
import pytest

from magic_scraper.browser import ingest_exchange, import_har
from magic_scraper.discovery import Discovery, discover
from magic_scraper.frontier import crawl_resources
from magic_scraper.frontier_spec import FrontierRequest
from magic_scraper.models import DiscoveryRequest
from magic_scraper.models import RecoveryRequest
from magic_scraper.openapi_contracts import inspect
from magic_scraper.recovery import resolve
from magic_scraper.transport import Transport

BASE = "https://publisher.test"
OLD = BASE + "/reports/old"
TARGET = BASE + "/archive/2026"


def contract(status=404, target_method="get"):
    return {
        "openapi": "3.1.1",
        "info": {"title": "Recovery fixture", "version": "1"},
        "servers": [{"url": BASE}],
        "paths": {
            "/reports/{id}": {
                "get": {
                    "operationId": "oldReport",
                    "parameters": [
                        {
                            "name": "id",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string"},
                        }
                    ],
                    "responses": {
                        str(status): {
                            "description": "Missing report",
                            "links": {
                                "archive": {
                                    "operationId": "archiveReport",
                                    "parameters": {"year": "$response.body#/year"},
                                }
                            },
                        }
                    },
                }
            },
            "/archive/{year}": {
                target_method: {
                    "operationId": "archiveReport",
                    "parameters": [
                        {
                            "name": "year",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "integer"},
                        }
                    ],
                    "responses": {"200": {"description": "Archive"}},
                }
            },
        },
    }


def policy(tmp_path, **kwargs):
    return DiscoveryRequest(
        url=BASE,
        allow_private=True,
        respect_robots=False,
        delay=0,
        requests_dir=str(tmp_path / "requests"),
        **kwargs,
    )


def serve(
    status,
    hits,
    *,
    title="Annual Population",
    populated=True,
    probe=False,
    headers=None,
    document=None,
):
    def respond(request):
        hits[str(request.url)] += 1
        path = request.url.path
        if path == "/":
            old = (
                '<script>fetch("/reports/old")</script>'
                if probe
                else '<a href="/reports/old">Annual Population</a>'
            )
            return httpx.Response(
                200,
                text=old + '<a href="/schema.json">API</a>',
                headers={"Content-Type": "text/html"},
            )
        if path == "/schema.json":
            return httpx.Response(200, json=document or contract(status))
        if path == "/reports/old":
            return httpx.Response(status, json={"year": 2026}, headers=headers)
        if path == "/archive/2026":
            return httpx.Response(
                200,
                text=f'<title>{title}</title><table><tr><td>population</td><td>{100 if populated else ""}</td></tr></table><a href="/data.csv">Download</a>',
                headers={"Content-Type": "text/html"},
            )
        return httpx.Response(404)

    return respond


def bindings(report):
    return [n for n in report["graph"]["nodes"] if n["kind"] == "openapi_link_binding"]


@pytest.mark.parametrize("status", [404, 410])
@pytest.mark.parametrize("probe", [False, True])
async def test_missing_response_retains_status_and_follows_declared_target(tmp_path, status, probe):
    req, hits = policy(tmp_path), Counter()
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve(status, hits, probe=probe))) as client:
        report = await discover(req, transport=Transport(req, client=client))
    assert hits[TARGET] == 1
    assert all(
        o["status_code"] == status and o["state"] == "not_found"
        for o in report["observations"]
        if o["url"] == OLD
    )
    assert any(b["attributes"]["resolved"] for b in bindings(report))
    assert any(n["kind"] == "download" and n["url"] == BASE + "/data.csv" for n in report["graph"]["nodes"])


@pytest.mark.parametrize("status", [404, 410])
@pytest.mark.parametrize(
    "title,populated,recovered",
    [
        ("Annual Population", True, True),
        ("Unrelated Revenue", True, False),
        ("Annual Population", False, False),
    ],
)
async def test_frontier_recovery_keeps_identity_and_field_gates(
    tmp_path, status, title, populated, recovered
):
    req = FrontierRequest(
        **policy(tmp_path).model_dump(),
        conventional_documents=False,
        recover_links=True,
        resources=[
            {
                "url": OLD,
                "title": "Annual Population",
                "required_fields": ["population"],
            }
        ],
        max_resources_per_run=1,
    )
    hits = Counter()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(serve(status, hits, title=title, populated=populated))
    ) as client:
        for _ in range(12):
            result = await crawl_resources(req, tmp_path / "out", client=client)
            if not result["states"].get("pending"):
                break
        assert not result["states"].get("pending")
        decisions = [json.loads(x) for x in (tmp_path / "out/recoveries.jsonl").read_text().splitlines()]
        decision = next(d for d in decisions if d["original_url"] == OLD)
        assert decision["state"] == ("recovered" if recovered else "unresolved")
        assert decision["selected_url"] == (TARGET if recovered else None)
        assert hits[TARGET] == 1
        before = dict(hits)
        replay = await crawl_resources(req, tmp_path / "out", client=client)
        assert replay["metrics"]["requests"] == 0 and dict(hits) == before


@pytest.mark.parametrize("status", [401, 403, 429, 500])
async def test_other_error_statuses_do_not_follow_links(tmp_path, status):
    req, hits = policy(tmp_path), Counter()
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve(status, hits))) as client:
        report = await discover(req, transport=Transport(req, client=client))
    assert not hits[TARGET] and not bindings(report)


@pytest.mark.parametrize("ingress", ["browser", "har"])
@pytest.mark.parametrize("status", [404, 410])
@pytest.mark.parametrize("late", [False, True])
async def test_captured_missing_response_joins_description_in_either_order(tmp_path, ingress, status, late):
    d = Discovery(policy(tmp_path))

    def description():
        inspect(d, contract(status), BASE + "/schema.json", "")

    def response():
        if ingress == "browser":
            ingest_exchange(d, OLD, "GET", status, '{"year":2026}', content_type="application/json")
        else:
            har = {
                "log": {
                    "entries": [
                        {
                            "request": {"url": OLD, "method": "GET"},
                            "response": {
                                "status": status,
                                "content": {
                                    "mimeType": "application/json",
                                    "text": '{"year":2026}',
                                },
                            },
                        }
                    ]
                }
            }
            path = tmp_path / "capture.har"
            path.write_text(json.dumps(har))
            import_har(d, path)

    try:
        for action in [response, description] if late else [description, response]:
            action()
        assert len(bindings(d.report())) == 1
        assert bindings(d.report())[0]["attributes"]["result"]["urls"] == [TARGET]
        assert d.transport.requests == 0
    finally:
        await d.transport.close()


@pytest.mark.parametrize("ingress", ["http", "browser"])
async def test_challenge_header_on_404_does_not_follow_link(tmp_path, ingress):
    req, hits = policy(tmp_path), Counter()
    if ingress == "http":
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(serve(404, hits, headers={"cf-mitigated": "challenge"}))
        ) as client:
            report = await discover(req, transport=Transport(req, client=client))
    else:
        d = Discovery(req)
        try:
            inspect(d, contract(), BASE + "/schema.json", "")
            ingest_exchange(
                d,
                OLD,
                "GET",
                404,
                '{"year":2026}',
                response_headers=[("cf-mitigated", "challenge")],
            )
            report = d.report()
        finally:
            await d.transport.close()
    assert not bindings(report) and not hits[TARGET]


@pytest.mark.parametrize("status", [404, 410])
@pytest.mark.parametrize(
    "title,populated,recovered",
    [
        ("Annual Population", True, True),
        ("Unrelated Revenue", True, False),
        ("Annual Population", False, False),
    ],
)
async def test_standalone_resolver_evaluates_observed_link(tmp_path, status, title, populated, recovered):
    values = policy(tmp_path).model_dump()
    values.update(
        url=OLD,
        seed_urls=[BASE],
        title="Annual Population",
        required_fields=["population"],
        search=False,
    )
    req, hits = RecoveryRequest(**values), Counter()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(serve(status, hits, title=title, populated=populated))
    ) as client:
        result = await resolve(req, transport=Transport(req, client=client))
    assert result["status"] == ("recovered" if recovered else "unresolved")
    assert result["selected_url"] == (TARGET if recovered else None)
    assert hits[TARGET] == 1
    assert any(c["url"] == TARGET and c["origin"] == "observed_response_link" for c in result["candidates"])


@pytest.mark.parametrize("boundary", ["depth", "no_probe", "write", "outside", "truncated", "missing_value"])
async def test_missing_link_keeps_existing_boundaries(tmp_path, boundary):
    kwargs, document, hits = {}, contract(), Counter()
    if boundary == "depth":
        kwargs["max_depth"] = 1
    elif boundary == "no_probe":
        kwargs["probe_apis"] = False
    elif boundary == "write":
        document = contract(target_method="post")
    elif boundary == "outside":
        document["paths"]["/archive/{year}"]["get"]["servers"] = [{"url": "https://untrusted.test"}]
    elif boundary == "truncated":
        kwargs["max_response_bytes"] = 1024
    req = policy(tmp_path, **kwargs)
    delegate = serve(404, hits, document=document)

    def respond(request):
        if request.url.path == "/reports/old" and boundary in (
            "truncated",
            "missing_value",
        ):
            hits[str(request.url)] += 1
            body = '{"year":2026,"padding":"' + "x" * 2000 + '"}' if boundary == "truncated" else "{}"
            return httpx.Response(404, text=body, headers={"Content-Type": "application/json"})
        return delegate(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        await discover(req, transport=Transport(req, client=client))
    assert not any("/archive/" in url for url in hits)


@pytest.mark.parametrize("resolver", ["frontier", "standalone"])
async def test_two_usable_replacements_stay_ambiguous(tmp_path, resolver):
    document, hits = contract(), Counter()
    links = document["paths"]["/reports/{id}"]["get"]["responses"]["404"]["links"]
    links["another"] = {"operationId": "archiveReport", "parameters": {"year": 2025}}
    delegate = serve(404, hits, document=document)

    def respond(request):
        if request.url.path == "/archive/2025":
            hits[str(request.url)] += 1
            return httpx.Response(
                200,
                text="<title>Annual Population</title><table><tr><td>population</td><td>100</td></tr></table>",
                headers={"Content-Type": "text/html"},
            )
        return delegate(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        if resolver == "frontier":
            req = FrontierRequest(
                **policy(tmp_path).model_dump(),
                conventional_documents=False,
                recover_links=True,
                resources=[
                    {
                        "url": OLD,
                        "title": "Annual Population",
                        "required_fields": ["population"],
                    }
                ],
            )
            await crawl_resources(req, tmp_path / "out", client=client)
            rows = [json.loads(x) for x in (tmp_path / "out/recoveries.jsonl").read_text().splitlines()]
            result = next(row for row in rows if row["original_url"] == OLD)
            assert result["state"] == "unresolved"
            assert result["reason"] == "ambiguous_observed_replacements"
        else:
            values = policy(tmp_path).model_dump()
            values.update(
                url=OLD,
                seed_urls=[BASE],
                title="Annual Population",
                required_fields=["population"],
                search=False,
            )
            req = RecoveryRequest(**values)
            result = await resolve(req, transport=Transport(req, client=client))
            assert result["status"] == "unresolved"
            assert any(w["reason"] == "ambiguous_observed_replacements" for w in result["warnings"])
        assert result["selected_url"] is None


@pytest.mark.parametrize("response_key", ["4XX", "default"])
async def test_error_response_range_and_default_are_eligible(tmp_path, response_key):
    document, hits = contract(), Counter()
    responses = document["paths"]["/reports/{id}"]["get"]["responses"]
    responses[response_key] = responses.pop("404")
    req = policy(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(serve(404, hits, document=document))
    ) as client:
        report = await discover(req, transport=Transport(req, client=client))
    assert hits[TARGET] == 1 and bindings(report)


@pytest.mark.parametrize("options", [{"max_depth": 0}, {"probe_apis": False}])
async def test_resolver_does_not_requeue_disabled_link(tmp_path, options):
    values = policy(tmp_path, **options).model_dump()
    values.update(url=OLD, seed_urls=[BASE + "/schema.json"], title="Annual Population", search=False)
    req, hits = RecoveryRequest(**values), Counter()
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve(404, hits))) as client:
        result = await resolve(req, transport=Transport(req, client=client))
    assert result["status"] == "unresolved" and not hits[TARGET]


async def test_usable_original_keeps_precedence_over_other_matches(tmp_path):
    values = policy(tmp_path).model_dump()
    values.update(
        url=OLD, seed_urls=[BASE], title="Annual Population", required_fields=["population"], search=False
    )
    req, hits = RecoveryRequest(**values), Counter()
    delegate = serve(404, hits)

    def respond(request):
        if str(request.url) == OLD:
            hits[OLD] += 1
            return httpx.Response(
                200,
                text='<title>Annual Population</title><table><tr><td>population</td><td>100</td></tr></table><a href="/archive/2026">Annual Population</a>',
                headers={"Content-Type": "text/html"},
            )
        return delegate(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await resolve(req, transport=Transport(req, client=client))
    assert result["status"] == "recovered" and result["selected_url"] == OLD
    assert sum(row["accepted"] for row in result["candidates"]) == 2
    assert not any(w["reason"] == "ambiguous_observed_replacements" for w in result["warnings"])
