"""Real JSON POST and executable GraphQL connections, including durable body cursors."""

import asyncio
import json
import sqlite3
import sys
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from graphql import build_schema, graphql_sync

from magic_scraper.browser import ingest_exchange
from magic_scraper.discovery import Discovery
from magic_scraper.explore import ExploreRequest, explore
from magic_scraper.harvest import HarvestRequest, harvest
from magic_scraper.models import ApiOperation, DiscoveryRequest
from magic_scraper.recipes import CollectionRecipe, compile_operation, initial_plan
from magic_scraper.request_templates import load_request, save_request

QUERY = """query Catalog($n:Int!, $cursor:String, $category:String!, $sort:String!) {
  listing:products(first:$n,after:$cursor,category:$category,sort:$sort) {
    edges { node { ...Fields } } pageInfo { endCursor hasNextPage } totalCount
  }
}
fragment Fields on Product { id name }
"""
PRIVATE = "fixture-body-private-marker"


@pytest.fixture
def post_site():
    state = {"calls": [], "gets": Counter(), "total": 2507, "mode": "normal"}
    schema = build_schema("""type Product { id:Int!, name:String! }
      type Edge { node:Product! } type PageInfo { endCursor:String, hasNextPage:Boolean! }
      type Connection { edges:[Edge!]!, pageInfo:PageInfo!, totalCount:Int! }
      type Query { products(first:Int!, after:String, category:String!, sort:String!):Connection!, mutation:String }
      type Mutation { deleteItem:Int }""")

    def products(_, info, first, after=None, category=None, sort=None):
        assert category == "books" and sort == "id"
        start = int(after.split("+")[1]) if after else 0
        if state["mode"] == "ignored":
            start = 0
        end = min(start + first, state["total"])
        return {
            "edges": [{"node": {"id": i, "name": f"product {i}"}} for i in range(start, end)],
            "pageInfo": {
                "endCursor": None if state["mode"] == "missing_cursor" else f"opaque+{end}",
                "hasNextPage": end < state["total"],
            },
            "totalCount": state["total"] + int(state["mode"] == "changed_total" and start > 0),
        }

    schema.query_type.fields["products"].resolve = products
    schema.query_type.fields["mutation"].resolve = lambda *_: "a normal field name"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send(self, status, data, kind="application/json", headers=None):
            raw = json.dumps(data).encode() if kind == "application/json" else data.encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            state["gets"][self.path] += 1
            if self.path == "/robots.txt":
                return self.send(200, state.get("robots", "User-agent: *\nDisallow:"), "text/plain")
            if self.path == "/ui":
                body = json.dumps(graph_body())
                return self.send(
                    200,
                    '<button id="show" onclick=\'fetch("/graphql",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify('
                    + body
                    + ")});this.disabled=true'>Show catalog</button>",
                    "text/html",
                )
            self.send(404, {"error": "missing"})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["calls"].append((self.path, body))
            if self.path in ("/graphql", "/"):
                result = graphql_sync(
                    schema,
                    body.get("query", ""),
                    variable_values=body.get("variables"),
                    operation_name=body.get("operationName"),
                )
                response = result.formatted
                if state["mode"] == "partial_errors":
                    response["errors"] = [{"message": "one branch failed"}]
                return self.send(200, response)
            if self.path == "/redirect":
                return self.send(302, {}, headers={"Location": "/target"})
            if self.path == "/search":
                assert body["filters"] == {"category": "books", "page": 2026} and body["sort"] == "id"
                limit = body["pagination"]["limit"]
                pos = (
                    (body["pagination"]["page"] - 1) * limit
                    if "page" in body["pagination"]
                    else body["pagination"]["offset"]
                )
                if state.get("slow") and pos >= 300:
                    time.sleep(1)
                rows = [
                    {"id": i, "name": f"product {i}"} for i in range(pos, min(pos + limit, state["total"]))
                ]
                if state["mode"] == "no_ids":
                    rows = [{"name": r["name"]} for r in rows]
                return self.send(200, {"items": rows, "total": state["total"]})
            if self.path == "/cursor":
                pos = int(body["cursor"].split("+")[1]) if body["cursor"] else 0
                end = min(pos + 300, state["total"])
                return self.send(
                    200,
                    {
                        "items": [{"id": i} for i in range(pos, end)],
                        "total": state["total"],
                        "next_cursor": "opaque+" + str(end) if end < state["total"] else None,
                    },
                )
            self.send(404, {"error": "missing"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", state
    server.shutdown()
    server.server_close()
    thread.join()


def graph_body():
    return {
        "query": QUERY,
        "operationName": "Catalog",
        "variables": {"n": 300, "cursor": "opaque+900", "category": "books", "sort": "id"},
    }


def search_body():
    return {
        "filters": {"category": "books", "page": 2026},
        "sort": "id",
        "pagination": {"offset": 900, "limit": 300},
        "token": PRIVATE,
    }


def request(recipe, **kw):
    return HarvestRequest(recipe=recipe, allow_private=True, respect_robots=False, delay=0, **kw)


async def test_body_offset_resume_preserves_filters_and_exact_ids(post_site, tmp_path):
    base, state = post_site
    recipe = CollectionRecipe(url=base + "/search", method="POST", read_only=True, json_body=search_body())
    first = await harvest(request(recipe, max_pages=2), tmp_path)
    assert first["status"] == "partial" and first["records"] == 600, first
    second = await harvest(request(recipe), tmp_path)
    assert second["status"] == "complete" and second["records"] == 2507, second
    assert [json.loads(line)["id"] for line in (tmp_path / "records.jsonl").read_text().splitlines()] == list(
        range(2507)
    )
    assert all(b["filters"]["page"] == 2026 and b["token"] == PRIVATE for _, b in state["calls"])
    assert PRIVATE not in (tmp_path / "job.json").read_text()
    assert (tmp_path / "job.sqlite3").stat().st_mode & 0o077 == 0


async def test_graphql_connection_variable_inference_and_resume(post_site, tmp_path):
    base, state = post_site
    recipe = CollectionRecipe(url=base + "/graphql", method="POST", json_body=graph_body())
    first = await harvest(request(recipe, max_pages=2), tmp_path)
    assert first["records"] == 600 and first["status"] == "partial", first
    assert state["calls"][0][1]["variables"]["cursor"] is None
    second = await harvest(request(recipe), tmp_path)
    assert second["records"] == 2507 and second["status"] == "complete", second
    assert second["recipe"]["row_path"] == "/data/listing/edges" and second["recipe"]["item_path"] == "/node"
    assert second["recipe"]["cursor_body_path"] == "/variables/cursor"
    assert second["recipe"]["has_more_path"] == "/data/listing/pageInfo/hasNextPage"
    assert second["coverage"] == "expected_count_matched"


async def test_browser_graphql_to_private_template_compiler_and_collection(post_site, tmp_path):
    base, _ = post_site
    templates = tmp_path / "private"
    result, report = await explore(
        ExploreRequest(
            url=base + "/ui",
            browser="chromium",
            allow_private=True,
            respect_robots=False,
            delay=0,
            max_states=2,
            max_actions=2,
            max_seconds=15,
            settle_ms=50,
            static_discovery=False,
            requests_dir=str(templates),
        ),
        tmp_path / "ui",
    )
    op = next(o for o in report["api_catalog"] if o["request_ref"])
    recipe = compile_operation(ApiOperation.model_validate(op), requests_dir=templates)
    assert recipe.json_body is None and recipe.request_ref
    assert QUERY not in json.dumps(report) and QUERY not in recipe.model_dump_json()
    collected = await harvest(request(recipe, requests_dir=str(templates)), tmp_path / "job")
    assert collected["records"] == 2507 and collected["status"] == "complete", collected
    assert Path(result["artifacts"]["api-catalog.json"]).is_file()


async def test_captured_json_post_requires_explicit_read_contract(post_site, tmp_path):
    base, _ = post_site
    d = Discovery(DiscoveryRequest(url=base, allow_private=True, requests_dir=str(tmp_path / "private")))
    try:
        op = ingest_exchange(
            d, base + "/search", "POST", 200, '{"items":[{"id":1}]}', request_body=json.dumps(search_body())
        )
        with pytest.raises(ValueError, match="read_only"):
            compile_operation(op, requests_dir=tmp_path / "private")
        recipe = compile_operation(op, allow_read_post=True, requests_dir=tmp_path / "private")
        assert PRIVATE not in recipe.model_dump_json() and PRIVATE not in json.dumps(op.model_dump())
        got = await harvest(request(recipe, requests_dir=str(tmp_path / "private")), tmp_path / "job")
        assert got["records"] == 2507
    finally:
        await d.transport.close()


@pytest.mark.parametrize(
    "mode,reason",
    [
        ("partial_errors", "api_error_envelope"),
        ("missing_cursor", "has_more_without_continuation"),
        ("ignored", "pagination_no_new_records"),
        ("changed_total", "source_total_changed"),
    ],
)
async def test_graphql_errors_and_bad_continuation_fail_explicitly(post_site, tmp_path, mode, reason):
    base, state = post_site
    state["mode"] = mode
    result = await harvest(
        request(CollectionRecipe(url=base + "/graphql", method="POST", json_body=graph_body())), tmp_path
    )
    assert result["status"] == "failed" and result["reason"] == reason, result


@pytest.mark.parametrize(
    "body",
    [
        {"query": "mutation Remove { deleteItem }"},
        {"query": "subscription Live { products { id } }"},
        {"query": "query A { mutation } query B { mutation }"},
        {"query": "query A { mutation }", "operationName": "Unknown"},
        {"extensions": {"persistedQuery": {"sha256Hash": "unknown"}}},
    ],
)
def test_graphql_unsupported_operations_are_rejected_before_network(body):
    with pytest.raises(ValueError):
        CollectionRecipe(url="https://example.com/graphql", method="POST", read_only=True, json_body=body)


def test_graphql_selects_named_query_not_unused_mutation():
    body = {"query": "mutation Remove { deleteItem } query Read { mutation }", "operationName": "Read"}
    assert CollectionRecipe(url="https://example.com/graphql", method="POST", json_body=body).method == "POST"


async def test_private_template_tamper_and_body_filter_change_are_detected(post_site, tmp_path):
    base, state = post_site
    templates = tmp_path / "private"
    ref = save_request(base + "/search", "POST", search_body(), templates)
    recipe = CollectionRecipe(url=base + "/search", method="POST", read_only=True, request_ref=ref)
    r = request(recipe, requests_dir=str(templates), max_pages=1)
    await harvest(r, tmp_path / "job")
    db = sqlite3.connect(tmp_path / "job/job.sqlite3")
    saved = json.loads(db.execute("SELECT value FROM meta WHERE key='state'").fetchone()[0])
    saved["next_body"]["filters"]["category"] = "changed"
    db.execute("UPDATE meta SET value=? WHERE key='state'", (json.dumps(saved),))
    db.commit()
    db.close()
    result = await harvest(r, tmp_path / "job")
    assert result["reason"] == "continuation_changed_body_filters"
    assert all(b["filters"]["category"] == "books" for _, b in state["calls"])
    (templates / (ref + ".json")).write_text("{}")
    with pytest.raises(ValueError, match="integrity"):
        load_request(ref, templates)


async def test_post_redirect_not_rewritten_to_get(post_site, tmp_path):
    base, state = post_site
    result = await harvest(
        request(CollectionRecipe(url=base + "/redirect", method="POST", read_only=True, json_body={})),
        tmp_path,
    )
    assert result["reason"] == "fetch:post_redirect_requires_new_recipe"
    assert not state["gets"]["/target"]


async def test_body_page_identity_preserves_no_id_records(post_site, tmp_path):
    base, state = post_site
    state["mode"] = "no_ids"
    result = await harvest(
        request(
            CollectionRecipe(url=base + "/search", method="POST", read_only=True, json_body=search_body())
        ),
        tmp_path,
    )
    assert result["status"] == "complete" and result["records"] == 2507, result


async def test_post_cli_body_and_recipe_changed_rejection(post_site, tmp_path):
    base, _ = post_site
    bodyfile = tmp_path / "body.json"
    bodyfile.write_text(json.dumps(graph_body()))
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "magic_scraper",
        "harvest",
        base + "/graphql",
        "--method",
        "POST",
        "--json-body",
        str(bodyfile),
        "--allow-private",
        "--ignore-robots",
        "--delay",
        "0",
        "--out",
        str(tmp_path / "job"),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode == 0, stderr.decode()
    assert json.loads(stdout)["records"] == 2507
    changed = graph_body()
    changed["variables"]["sort"] = "different"
    with pytest.raises(ValueError, match="Recipe changed"):
        await harvest(
            request(CollectionRecipe(url=base + "/graphql", method="POST", json_body=changed)),
            tmp_path / "job",
        )


def test_ambiguous_body_pagination_is_not_guessed():
    recipe = CollectionRecipe(
        url="https://example.com/search",
        method="POST",
        read_only=True,
        json_body={"offset": 0, "pagination": {"page": 1}},
    )
    with pytest.raises(ValueError, match="Ambiguous"):
        initial_plan(recipe)


async def test_body_page_and_generic_cursor_modes(post_site, tmp_path):
    base, _ = post_site
    body = search_body()
    body["pagination"] = {"page": 9, "limit": 300}
    page = await harvest(
        request(CollectionRecipe(url=base + "/search", method="POST", read_only=True, json_body=body)),
        tmp_path / "page",
    )
    cursor = await harvest(
        request(
            CollectionRecipe(
                url=base + "/cursor",
                method="POST",
                read_only=True,
                json_body={"cursor": "opaque+900", "filter": "books"},
            )
        ),
        tmp_path / "cursor",
    )
    assert page["status"] == cursor["status"] == "complete"
    assert page["records"] == cursor["records"] == 2507


async def test_post_process_kill_resumes_atomic_body_checkpoint(post_site, tmp_path):
    base, state = post_site
    state["slow"] = True
    recipe = CollectionRecipe(url=base + "/search", method="POST", read_only=True, json_body=search_body())
    recipe_file = tmp_path / "recipe.json"
    recipe_file.write_text(recipe.model_dump_json())
    folder = tmp_path / "job"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "magic_scraper",
        "harvest",
        "--recipe",
        str(recipe_file),
        "--out",
        str(folder),
        "--allow-private",
        "--ignore-robots",
        "--delay",
        "0",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    saved = None
    try:
        for _ in range(300):
            if (folder / "job.sqlite3").exists():
                with sqlite3.connect(folder / "job.sqlite3") as db:
                    try:
                        saved = json.loads(
                            db.execute("SELECT value FROM meta WHERE key='state'").fetchone()[0]
                        )
                    except (sqlite3.Error, TypeError):
                        pass
                if saved and saved["page_count"] == 1:
                    break
            await asyncio.sleep(0.02)
        assert saved and saved["page_count"] == 1
        assert saved["next_body"]["pagination"]["offset"] == 300 and saved["row_count"] == 300
    finally:
        if process.returncode is None:
            process.kill()
        await process.communicate()
    state["slow"] = False
    result = await harvest(request(recipe), folder)
    assert result["status"] == "complete" and result["records"] == 2507
    assert [json.loads(line)["id"] for line in (folder / "records.jsonl").read_text().splitlines()] == list(
        range(2507)
    )


def test_graphql_document_cannot_be_used_as_cursor_slot():
    recipe = CollectionRecipe(
        url="https://example.com/graphql", method="POST", json_body=graph_body(), cursor_body_path="/query"
    )
    with pytest.raises(ValueError, match="variables"):
        initial_plan(recipe)


def test_comment_and_fragment_led_documents_are_redacted():
    from magic_scraper.urls import clean

    for query in (
        '# comment\nquery X { product(filter:"' + PRIVATE + '") { id } }',
        'fragment F on Product { id } query X { product(filter:"' + PRIVATE + '") { ...F } }',
    ):
        assert PRIVATE not in json.dumps(clean({"query": query}))


@pytest.mark.asyncio
async def test_root_graphql_allowed_by_end_anchored_robots_rule(post_site, tmp_path):
    base, state = post_site
    state["robots"] = "User-agent: *\nAllow: /$\nDisallow: /"
    recipe = CollectionRecipe(url=base + "/", method="POST", json_body=graph_body(), key_paths=["/id"])
    result = await harvest(HarvestRequest(recipe=recipe, allow_private=True, delay=0), tmp_path / "allowed")
    assert result["status"] == "complete" and result["records"] == 2507
    calls = len(state["calls"])
    denied = recipe.model_copy(update={"url": base + "/graphql"})
    result = await harvest(HarvestRequest(recipe=denied, allow_private=True, delay=0), tmp_path / "denied")
    assert result["reason"] == "robots_disallow_or_unavailable"
    assert len(state["calls"]) == calls


@pytest.mark.asyncio
async def test_robots_matching_specificity_groups_and_sitemap(post_site):
    base, state = post_site
    state["robots"] = """User-agent: *
Disallow: /
User-agent: MagicScraper
Disallow: /catalog/*
Allow: /catalog/public/
Disallow: /same
Allow: /same
User-agent: magicscraper
Disallow: /café
Sitemap: /sitemap.xml
"""
    discovery = Discovery(DiscoveryRequest(url=base, allow_private=True, delay=0))
    try:
        for path, expected in [
            ("/", True),
            ("/catalog/private", False),
            ("/catalog/public/items", True),
            ("/same", True),
            ("/caf%C3%A9", False),
        ]:
            assert await discovery.robots_allowed(base + path) is expected
        assert state["gets"]["/robots.txt"] == 1
        assert (base + "/sitemap.xml", "sitemap") in discovery.queued
    finally:
        await discovery.transport.close()
