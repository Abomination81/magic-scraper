"""V3 behavior tests against real local HTTP, SQLite, CLI, and an optional browser."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from magic_scraper.apis import Candidate, js_candidates
from magic_scraper.artifacts import write_bundle
from magic_scraper.browser import import_har
from magic_scraper.discovery import Discovery, discover
from magic_scraper.graph import Store
from magic_scraper.models import Action, DiscoveryRequest, RecoveryRequest
from magic_scraper.recovery import resolve
from magic_scraper.transport import Transport, classify
from magic_scraper.urls import normalize_url, resource_identity

EMPLOYER = "/t/DOA/views/FindAnEmployerW3P/FindAnEmployer"
SIBLING = "/t/DOA/views/BusinessSearchW3P/BusinessSearch"
ROWS = [
    {"id": i, "contact_first_name": f"Person{i}", "contact_last_name": "Fixture", "contact_title": "Owner"}
    for i in range(2505)
]


@pytest.fixture
def site():
    hits = Counter()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            hits[self.path] += 1
            path = self.path.split("?")[0]
            routes = {
                "/": (
                    "text/html",
                    '<html><title>Directory</title><a href="/catalog">Catalog</a><a href="/private">Private</a><a href="/soft404">Old</a><iframe src="/embedded"></iframe><script src="/assets/app.js"></script><form action="/search" method="post"><input name="query"></form></html>',
                ),
                "/robots.txt": ("text/plain", "User-agent: *\nDisallow: /private\nSitemap: /sitemap.xml"),
                "/sitemap.xml": (
                    "application/xml",
                    "<sitemapindex><sitemap><loc>/child.xml</loc></sitemap></sitemapindex>",
                ),
                "/child.xml": ("application/xml", "<urlset><url><loc>/only-sitemap</loc></url></urlset>"),
                "/only-sitemap": ("text/html", "<html><title>Sitemap-only page</title></html>"),
                "/catalog": (
                    "text/html",
                    f'<html><title>Official employer catalog</title><a href="{SIBLING}">Business Search</a><a href="{EMPLOYER}">Find an Employer</a></html>',
                ),
                EMPLOYER: (
                    "text/html",
                    '<html><title>Find an Employer</title><script>fetch("/api/employers")</script></html>',
                ),
                SIBLING: (
                    "text/html",
                    '<html><title>Business Search</title><script>fetch("/api/directory")</script></html>',
                ),
                "/embedded": (
                    "text/html",
                    '<html><title>Embedded dataset</title><script>fetch("/api/embedded")</script></html>',
                ),
                "/assets/app.js": (
                    "text/javascript",
                    'const base="/api"; fetch(base+"/records"); fetch("/api/search?q=one"); fetch("/api/search?q=two"); fetch(`/api/detail/${id}`); const r={path:"/lazy"}; import("./extra.js"); //# sourceMappingURL=app.js.map',
                ),
                "/assets/extra.js": ("text/javascript", 'fetch("/api/from-import")'),
                "/assets/app.js.map": (
                    "application/json",
                    json.dumps(
                        {
                            "version": 3,
                            "sources": ["original.js"],
                            "sourcesContent": ['fetch("/api/from-map")'],
                        }
                    ),
                ),
                "/runtime-only": ("text/html", '<html><script>fetch("/api/runtime")</script></html>'),
                "/api/runtime": ("application/json", '[{"runtime":true}]'),
                "/lazy": ("text/html", "<html><title>Lazy route</title></html>"),
                "/openapi.json": (
                    "application/json",
                    json.dumps(
                        {
                            "openapi": "3.1.0",
                            "info": {"title": "Fixture API"},
                            "paths": {
                                "/api/documented": {"get": {"operationId": "list"}},
                                "/api/never-post": {"post": {}},
                                "/api/entity/{id}": {"get": {}},
                            },
                            "webhooks": {"changed": {}},
                        }
                    ),
                ),
                "/api/employers": ("application/json", json.dumps({"results": ROWS, "total": 2505})),
                "/api/directory": (
                    "application/json",
                    json.dumps({"results": [{"id": 1, "business_name": "Fixture"}]}),
                ),
                "/api/records": (
                    "application/json",
                    json.dumps({"records": [{"id": 1, "name": "Record"}], "next_cursor": "abc"}),
                ),
                "/api/search": ("application/json", json.dumps({"results": [{"id": 1, "query": self.path}]})),
                "/api/embedded": ("application/json", '[{"id":2,"embedded_field":"yes"}]'),
                "/api/from-map": ("application/json", '[{"id":3,"source":"map"}]'),
                "/api/from-import": ("application/json", '[{"id":4,"source":"import"}]'),
                "/api/documented": ("application/json", '[{"id":5,"name":"documented"}]'),
                "/soft404": ("text/html", "<html><title>Page not found</title></html>"),
                "/headers-only": (
                    "text/html",
                    "<html><title>Find an Employer</title><table><tr><th>owner_name</th></tr><tr><td></td></tr></table></html>",
                ),
                "/browser": (
                    "text/html",
                    '<html><title>Browser fixture</title><input id="query"><button id="go">Search</button><div id="result"></div><script>document.getElementById("go").onclick=async()=>{let r=await fetch("/api/post-search",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({query:document.getElementById("query").value})});document.getElementById("result").textContent=JSON.stringify(await r.json());const a=document.createElement("a");a.href="/runtime-only";a.textContent="Runtime link";document.body.append(a)};</script></html>',
                ),
            }
            if path == "/redirect":
                self.send_response(302)
                self.send_header("Location", EMPLOYER)
                self.end_headers()
                return
            if path == "/private-redirect":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:1/secret")
                self.end_headers()
                return
            if path == "/throttle":
                self.send_response(429)
                self.send_header("Retry-After", "60")
                self.end_headers()
                return
            if path == "/huge":
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"x" * 5000)
                return
            if path not in routes:
                self.send_response(404)
                self.end_headers()
                return
            ct, body = routes[path]
            self.send_response(200)
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(body.encode())))
            self.end_headers()
            self.wfile.write(body.encode())

        def do_POST(self):
            hits["POST " + self.path] += 1
            size = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(size) or b"{}")
            data = json.dumps({"results": [{"id": 7, "query": body.get("query")}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", hits
    server.shutdown()
    server.server_close()
    thread.join()


def request(url, **kw):
    return DiscoveryRequest(url=url, allow_private=True, delay=0, timeout=2, **kw)


async def test_site_map_and_api_discovery(site):
    base, hits = site
    report = await discover(request(base))
    urls = {n["url"] for n in report["graph"]["nodes"]}
    for path in ("/only-sitemap", "/embedded", "/lazy", "/assets/extra.js", "/assets/app.js.map"):
        assert base + path in urls
    assert not hits["/private"]
    assert not hits["POST /api/never-post"]
    operations = report["api_catalog"]
    for path in ("/api/records", "/api/embedded", "/api/from-map", "/api/from-import", "/api/documented"):
        assert any(o["url"] == base + path and o["state"] == "validated" for o in operations), path
    search = [o for o in operations if "/api/search?" in o["url"]]
    assert len(search) == 1 and len(search[0]["request_shape"]["query_examples"]) == 2
    dynamic = next(o for o in operations if "/api/detail/" in o["url"])
    assert dynamic["unresolved"] and dynamic["state"] == "candidate"
    assert report["coverage"]["whole_site_complete"] is False
    assert all(e["source"] in {n["id"] for n in report["graph"]["nodes"]} for e in report["graph"]["edges"])


async def test_recover_original_dashboard_and_reject_sibling(site, tmp_path):
    base, hits = site
    policy = RecoveryRequest(
        url=base + "/old/#/site/DLILMIPub/views/FindAnEmployerW3P/FindAnEmployer",
        seed_urls=[base + "/catalog"],
        candidate_urls=[base + SIBLING],
        required_fields=["contact_first_name", "contact_title"],
        search=False,
        allow_private=True,
        delay=0,
    )
    store = Store(tmp_path)
    try:
        result = await resolve(policy, store=store)
        assert result["status"] == "recovered", result["candidates"]
        assert result["selected_url"] == base + EMPLOYER
        sibling = next(c for c in result["candidates"] if c["url"] == base + SIBLING)
        assert not sibling["accepted"] and "stable_resource_identity_mismatch" in sibling["reasons"]
        assert "contact_title" in sibling["missing_fields"]
        from magic_scraper.recovery import identity_key

        assert store.alias(identity_key(policy))["url"] == base + EMPLOYER
    finally:
        store.close()
    op = next(o for o in result["api_catalog"] if o["url"] == base + "/api/employers")
    assert op["record_count_observed"] == 2505
    assert result["record_completeness"] == "not_evaluated"


async def test_populated_fields_are_required_and_siblings_do_not_leak(site):
    base, _ = site
    result = await resolve(
        RecoveryRequest(
            url=base + "/gone",
            title="Find an Employer",
            candidate_urls=[base + "/headers-only"],
            seed_urls=[base + "/catalog"],
            required_fields=["owner_name"],
            search=False,
            allow_private=True,
            delay=0,
        )
    )
    assert result["selected_url"] is None
    heading = next(c for c in result["candidates"] if c["url"] == base + "/headers-only")
    assert heading["missing_fields"] == ["owner_name"]
    assert not heading["accepted"]


async def test_budgets_and_redirect_scope(site):
    base, hits = site
    report = await discover(request(base, max_requests=3))
    assert report["metrics"]["requests"] <= 3
    assert report["status"] == "partial"
    transport = Transport(request(base))
    try:
        redir = await transport.get(base + "/private-redirect")
        assert redir.state == "out_of_scope"
        assert transport.requests == 1
        rate = await transport.get(base + "/throttle")
        assert rate.state == "rate_limited"
        assert hits["/throttle"] == 1
    finally:
        await transport.close()


async def test_truncated_response_is_not_validated(site):
    base, _ = site
    transport = Transport(request(base, max_response_bytes=1024))
    try:
        response = await transport.get(base + "/huge")
        assert response.state == "truncated" and response.size == 1024
    finally:
        await transport.close()


def test_har_keeps_graphql_operations_and_redacts_secrets(tmp_path):
    d = Discovery(request("https://fixture.example/"))
    entries = []
    for name in ("People", "Companies"):
        entries.append(
            {
                "request": {
                    "url": "https://fixture.example/graphql?token=SECRET",
                    "method": "POST",
                    "postData": {
                        "text": json.dumps(
                            {
                                "operationName": name,
                                "query": f"query {name} {{ rows {{ id }} }}",
                                "api_key": "SECRET",
                            }
                        )
                    },
                },
                "response": {
                    "status": 200,
                    "content": {"text": '{"data":{"rows":[{"id":1,"name":"Fixture"}]}}'},
                },
            }
        )
    path = tmp_path / "sample.har"
    path.write_text(json.dumps({"log": {"entries": entries}}))
    import_har(d, path)
    assert len(d.catalog.operations) == 2
    assert {o.operation_name for o in d.catalog.operations.values()} == {"People", "Companies"}
    assert all(o.state == "observed" for o in d.catalog.operations.values())
    report = d.report()
    artifacts = write_bundle(report, tmp_path / "bundle")
    assert "SECRET" not in Path(artifacts["report.json"]).read_text()
    assert len(json.loads(Path(artifacts["api-catalog.json"]).read_text())) == 2


def test_graph_html_does_not_execute_scraped_markup(tmp_path):
    d = Discovery(request("https://fixture.example/"))
    d.graph.node("page", "https://fixture.example/", label="</script><script>alert(1)</script>")
    paths = write_bundle(d.report(), tmp_path)
    text = Path(paths["site-map.html"]).read_text()
    assert "</script><script>alert(1)" not in text
    assert "\\u003c/script" in text


def test_identity_fragments_and_url_rules():
    old = "https://old.example/#/site/Old/views/FindAnEmployerW3P/FindAnEmployer"
    new = "https://new.example/t/New/views/FindAnEmployerW3P/FindAnEmployer"
    assert resource_identity(old) == resource_identity(new)
    assert normalize_url("https://EXAMPLE.com/a?x=1&x=2#/route") == "https://example.com/a?x=1&x=2#/route"
    for bad in ("file:///etc/passwd", "https://user:password@example.com", "javascript:alert(1)"):
        with pytest.raises(ValueError):
            normalize_url(bad)
    with pytest.raises(ValueError):
        DiscoveryRequest(url=new, max_requests=0)


def test_ast_literal_dynamic_and_http_methods():
    result = js_candidates(
        'const b="/api"; fetch(b+"/rows"); axios.post("/search", {query:"name"}); fetch(`/item/${id}`);',
        "https://fixture.example/dir/page",
    )
    assert any(c.url == "https://fixture.example/api/rows" and c.method == "GET" for c in result)
    assert any(c.url == "https://fixture.example/search" and c.method == "POST" for c in result)
    assert any(c.unresolved for c in result)


def test_cloudflare_asset_is_not_a_challenge():
    assert (
        classify(200, '<html><a href="/cdn-cgi/l/email-protection">Contact</a></html>', "text/html")
        == "accessible"
    )
    assert classify(200, "<html><title>Just a moment</title>cf_chl</html>", "text/html") == "challenge"


def test_cli_writes_complete_bundle(site, tmp_path):
    base, _ = site
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "magic_scraper",
            "discover",
            base,
            "--allow-private",
            "--delay",
            "0",
            "--out",
            str(tmp_path / "out"),
            "--state-dir",
            str(tmp_path / "state"),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode in (0, 2), result.stderr
    output = json.loads(result.stdout)
    assert output["validated_api_operations"] >= 3
    assert Path(output["artifacts"]["site-map.html"]).is_file()
    assert Path(tmp_path / "state/discovery.sqlite3").is_file()


async def test_mcp_exposes_validated_v3_contracts():
    from magic_scraper.mcp import mcp

    tools = await mcp.list_tools()
    assert {t.name for t in tools} == {
        "discover_site",
        "discover_apis",
        "resolve_resource",
        "download_resource",
        "compile_api_recipe",
        "harvest_api",
        "explore_site",
        "prepare_access_profile",
        "inspect_access_profile",
        "inspect_tableau_view",
        "plan_tableau_collections",
        "harvest_collection_batch",
        "discover_tableau_paths",
        "harvest_tableau_adaptive",
        "plan_file_downloads",
        "download_file_batch",
        "harvest_arcgis_attachments",
        "harvest_hub_repository",
        "extract_parquet_files",
        "extract_delimited_files",
        "extract_spreadsheet_files",
        "extract_archive_files",
        "extract_jsonlines_files",
        "extract_json_files",
        "extract_pdf_documents",
        "harvest_arcgis_relationships",
        "reconcile_datasets",
        "discover_resource_frontier",
        "acquire_discovered_resources",
        "harvest_export_job",
        "compile_captured_api",
        "discover_access_paths",
        "audit_saved_records",
        "read_public_catalog",
        "extract_saved_html",
        "solve_captcha_tool",
    }
    assert "request" in next(t for t in tools if t.name == "discover_site").inputSchema["properties"]
    export = next(t for t in tools if t.name == "harvest_export_job")
    assert set(export.inputSchema["required"]) == {"request", "output_dir"}
    assert export.inputSchema["$defs"]["ExportRequest"]["additionalProperties"] is False
    acquisition = next(t for t in tools if t.name == "acquire_discovered_resources")
    assert set(acquisition.inputSchema["required"]) == {"request", "output_dir"}
    contract = acquisition.inputSchema["$defs"]["AcquisitionRequest"]
    assert contract["additionalProperties"] is False
    assert {"discovery", "downloads", "documents", "harvest", "max_stages_per_run"} <= set(
        contract["properties"]
    )
    tableau = next(t for t in tools if t.name == "inspect_tableau_view")
    assert set(tableau.inputSchema["required"]) == {"request", "output_dir"}
    frontier = next(t for t in tools if t.name == "discover_resource_frontier")
    assert set(frontier.inputSchema["required"]) == {"request", "output_dir"}
    definition = frontier.inputSchema["$defs"]["FrontierRequest"]
    assert definition["additionalProperties"] is False
    assert {"imports", "resources", "max_resources_per_run", "max_checkpoint_bytes"} <= set(
        definition["properties"]
    )


async def test_browser_observes_post_without_static_replay(site):
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        if not Path(p.chromium.executable_path).exists():
            pytest.skip("Chromium binary not installed")
    base, hits = site
    report = await discover(
        request(
            base + "/browser",
            browser="chromium",
            max_pages=4,
            actions=[
                Action(kind="fill", selector="#query", value="mechanic"),
                Action(kind="click", selector="#go"),
                Action(kind="wait_for", selector="#result:not(:empty)"),
            ],
        )
    )
    op = next(o for o in report["api_catalog"] if o["method"] == "POST" and o["record_count_observed"])
    assert op["state"] == "observed" and op["body_fields"] == ["query"]
    assert hits["POST /api/post-search"] == 1


async def test_search_to_publisher_catalog_to_cross_host_frame():
    import httpx

    old = "https://dataportal.mt.gov/#/site/Old/views/FindAnEmployerW3P/FindAnEmployer"
    new = "https://tableau-ext.mt.gov" + EMPLOYER
    seen = []

    def handler(req):
        seen.append(str(req.url))
        pages = {
            "https://data.mt.gov/catalog": '<html><a href="/detail">Find an Employer</a></html>',
            "https://data.mt.gov/detail": f'<html><title>Employer detail</title><iframe src="{new}"></iframe></html>',
            new: '<html><script>fetch("/api/owners")</script></html>',
        }
        if str(req.url) == "https://tableau-ext.mt.gov/api/owners":
            return httpx.Response(200, json={"rows": [{"owner_name": "Fixture Owner"}]})
        if str(req.url) in pages:
            return httpx.Response(200, text=pages[str(req.url)], headers={"content-type": "text/html"})
        return httpx.Response(404)

    class Search:
        async def search(self, query, limit):
            return [{"href": "https://data.mt.gov/catalog"}, {"href": "https://unrelated.example" + EMPLOYER}]

    policy = RecoveryRequest(
        url=old,
        title="Find an Employer",
        required_fields=["owner_name"],
        allow_private=True,
        delay=0,
        max_pages=30,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        transport = Transport(policy, client=client)
        report = await resolve(policy, transport=transport, search_provider=Search())
    assert report["selected_url"] == new, report["candidates"]
    selected = next(c for c in report["candidates"] if c["accepted"])
    assert selected["publisher_relationship_verified"]
    assert "https://tableau-ext.mt.gov/api/owners" in seen
    unrelated = next(c for c in report["candidates"] if "unrelated.example" in c["url"])
    assert not unrelated["publisher_relationship_verified"]


async def test_saved_alias_is_revalidated_not_blindly_accepted(site, tmp_path):
    from magic_scraper.recovery import identity_key

    base, _ = site
    policy = RecoveryRequest(
        url=base + "/gone",
        title="Find an Employer",
        required_fields=["owner_name"],
        allow_private=True,
        delay=0,
        search=False,
    )
    store = Store(tmp_path)
    try:
        store.save_alias(identity_key(policy), base + "/headers-only", {"accepted": True})
        result = await resolve(policy, store=store)
        assert result["selected_url"] is None
        cached = next(c for c in result["candidates"] if c["origin"] == "saved_alias_revalidated")
        assert not cached["accepted"] and cached["missing_fields"] == ["owner_name"]
    finally:
        store.close()


async def test_dead_site_is_unavailable_and_operation_cap_is_partial():
    import httpx

    policy = request("https://fixture.example/", max_operations=1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(404))) as client:
        report = await discover(policy, transport=Transport(policy, client=client))
        assert report["status"] == "unavailable"

    def handler(req):
        if req.url.path == "/":
            return httpx.Response(
                200,
                text='<html><script>fetch("/a"); fetch("/b")</script></html>',
                headers={"content-type": "text/html"},
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await discover(policy, transport=Transport(policy, client=client))
    assert report["status"] == "partial" and report["coverage"]["operations_omitted_by_limit"] >= 1


def test_public_suffix_and_fragment_redaction():
    from magic_scraper.recovery import publisher_domain
    from magic_scraper.urls import safe_url

    assert publisher_domain("https://dataportal.mt.gov") == publisher_domain("https://data.mt.gov")
    assert publisher_domain("https://one.github.io") != publisher_domain("https://two.github.io")
    assert publisher_domain("https://one.co.uk") != publisher_domain("https://two.co.uk")
    assert "SECRET" not in safe_url("https://example.org/?accessToken=SECRET#/route?apiKey=SECRET")


async def test_browser_discovered_links_are_crawled_and_budget_holds(site):
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        if not Path(p.chromium.executable_path).exists():
            pytest.skip("Chromium binary not installed")
    base, hits = site
    # The fixture creates this link only after its explicit search click.
    report = await discover(
        request(
            base + "/browser",
            browser="chromium",
            max_requests=30,
            max_pages=15,
            actions=[Action(kind="click", selector="#go")],
        )
    )
    assert hits["/runtime-only"] == 1
    assert any(o["url"] == base + "/api/runtime" and o["state"] == "validated" for o in report["api_catalog"])
    assert report["metrics"]["requests"] <= 30
    assert "chromium" in report["metrics"]["engines"]


async def test_get_graphql_mutation_is_not_probed(site):
    base, hits = site
    d = Discovery(request(base))
    from urllib.parse import urlencode

    url = base + "/graphql?" + urlencode({"query": "mutation Delete { deleteRecord(id:1) }"})
    proof = d.graph.proof(base, "test")
    d.add_api(Candidate(url), base, proof)
    await d.run()
    assert not any("/graphql?" in path for path in hits)


async def test_bootstrap_configuration_is_not_owner_record_evidence():
    d = Discovery(request("https://fixture.example/"))
    try:
        node = d.graph.node("page", d.request.url)
        d.inspect_html(
            '<html><script type="application/json">{"owner_name":"Workbook administrator","feature":true}</script></html>',
            d.request.url,
            0,
            node,
        )
        assert "owner_name" not in d.page_fields[d.request.url]
    finally:
        await d.transport.close()


async def test_redirect_to_wrong_workbook_is_rejected():
    import httpx

    old = "https://fixture.example" + EMPLOYER
    wrong = "https://fixture.example" + SIBLING

    def handler(req):
        if str(req.url) == old:
            return httpx.Response(302, headers={"location": wrong})
        if str(req.url) == wrong:
            return httpx.Response(
                200, text="<html>Business Search</html>", headers={"content-type": "text/html"}
            )
        return httpx.Response(404)

    policy = RecoveryRequest(url=old, search=False, allow_private=True, delay=0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await resolve(policy, transport=Transport(policy, client=client))
    assert report["selected_url"] is None
    assert all(not c["accepted"] for c in report["candidates"])


async def test_missing_openapi_query_arguments_are_not_guessed(site):
    base, hits = site
    d = Discovery(request(base))
    node = d.graph.node("data", base + "/spec")
    d.inspect_json(
        {
            "openapi": "3.1.0",
            "paths": {
                "/api/needs-id": {"get": {"parameters": [{"name": "id", "in": "query", "required": True}]}}
            },
        },
        base + "/spec",
        0,
        node,
    )
    report = await d.run()
    op = next(o for o in report["api_catalog"] if "needs-id" in o["url"])
    assert op["unresolved"] and op["state"] == "candidate"
    assert not any("/api/needs-id" in path for path in hits)


def test_inline_graphql_secrets_and_invalid_url_credentials_are_not_exported():
    from magic_scraper.urls import clean, safe_url
    from urllib.parse import urlencode

    query = 'query Login { login(password:"SECRET") { id } }'
    assert "SECRET" not in json.dumps(clean({"query": query}))
    assert "SECRET" not in safe_url("https://example.org/graphql?" + urlencode({"query": query}))
    result = subprocess.run(
        [sys.executable, "-m", "magic_scraper", "discover", "https://user:SECRET@example.org"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 3 and "SECRET" not in result.stderr


async def test_tableau_session_metadata_is_not_business_owner_evidence():
    from magic_scraper.browser import ingest_exchange

    d = Discovery(request("https://fixture.example" + EMPLOYER))
    try:
        ingest_exchange(
            d,
            "https://fixture.example/vizql/t/DOA/w/FindAnEmployerW3P/v/FindAnEmployer/startSession/viewing",
            "POST",
            200,
            json.dumps(
                {
                    "owner_name": "Workbook Admin",
                    "workbook_owner_friendly_name": "Admin",
                    "features": {"enabled": True},
                }
            ),
        )
        op = next(iter(d.catalog.operations.values()))
        assert op.response_kind == "application_state"
        assert op.record_count_observed == 0 and not op.populated_fields
        assert "owner_name" in op.response_fields
        from magic_scraper.recovery import candidate_fields

        assert "owner_name" not in candidate_fields(d, d.request.url)
    finally:
        await d.transport.close()


async def test_recovery_reserves_budget_for_cross_host_replacement():
    import httpx

    old = "https://old.example/#/site/Old/views/FindAnEmployerW3P/FindAnEmployer"
    catalog = "https://publisher.example/catalog"
    moved = "https://new.example" + EMPLOYER

    def handler(req):
        url = str(req.url)
        if url == catalog:
            html = (
                "<html>"
                + "".join(f'<a href="/decoy/{i}">Unrelated</a>' for i in range(40))
                + f'<a href="{moved}">Find an Employer</a></html>'
            )
            return httpx.Response(200, text=html, headers={"content-type": "text/html"})
        if url == moved:
            return httpx.Response(
                200,
                text="<html><table><tr><th>owner_name</th></tr><tr><td>Fixture Owner</td></tr></table></html>",
                headers={"content-type": "text/html"},
            )
        return httpx.Response(404)

    policy = RecoveryRequest(
        url=old,
        seed_urls=[catalog],
        required_fields=["owner_name"],
        search=False,
        allow_private=True,
        delay=0,
        max_pages=10,
        max_requests=20,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await resolve(policy, transport=Transport(policy, client=client))
    assert report["selected_url"] == moved, report["candidates"]
    assert report["metrics"]["requests"] <= 20 and report["coverage"]["visited_pages"] <= 10


async def test_redirect_recovery_returns_destination_url(site):
    base, _ = site
    result = await resolve(
        RecoveryRequest(
            url=base + "/redirect",
            title="Find an Employer",
            required_fields=["contact_title"],
            search=False,
            allow_private=True,
            delay=0,
        )
    )
    assert result["selected_url"] == base + EMPLOYER, result["candidates"]


async def test_direct_bootstrap_json_cannot_supply_record_fields():
    d = Discovery(request("https://fixture.example/"))
    url = "https://fixture.example/vizql/w/Book/v/View/startSession/viewing"
    try:
        node = d.graph.node("data", url)
        d.inspect_json({"owner_name": "Workbook Admin"}, url, 0, node)
        assert "owner_name" not in d.page_fields.get(url, set())
    finally:
        await d.transport.close()


def test_tableau_hidden_error_dialog_does_not_mark_healthy_shell_failed():
    shell = '<html><title>Tableau</title><style>#tabBootErr { display: none; }</style><div id="tabBootErr">Unexpected Error</div><script>var message="Unexpected server error";</script></html>'
    assert classify(200, shell, "text/html") == "accessible"
    assert (
        classify(200, "<html><title>Tableau</title><h1>Unexpected Error</h1></html>", "text/html")
        == "application_error"
    )
