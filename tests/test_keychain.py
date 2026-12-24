"""Compact MCP contract, local HTTP integration and durable acquisition."""

import asyncio
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading

import pytest

from magic_scraper import keychain_results as store
from magic_scraper.keychain import (
    collect_site,
    collection_job,
    find_tools,
    mcp,
    read_result,
    run_tool,
    scrape,
    scrape_batch,
    specialists,
)
from magic_scraper.page_extract import extract_page, selectors


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "ROOT", tmp_path / "keychain")


@pytest.fixture(scope="module")
def server():
    hits = Counter()

    class Site(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            hits["POST"] += 1
            self.send_error(405)

        def do_GET(self):
            hits[self.path] += 1
            status, mime, extra = 200, "text/html; charset=utf-8", {}
            if self.path == "/robots.txt":
                body, mime = "User-agent: *\nDisallow: /private", "text/plain"
            elif self.path == "/moved":
                status, body, extra = 302, "", {"location": "/private"}
            elif self.path == "/exit":
                status, body, extra = 302, "", {"location": "https://other.test/file?token=hide"}
            elif self.path == "/blocked":
                body = '<html><title>Just a moment</title><script src="/cf_chl"></script></html>'
            elif self.path.startswith("/flagged/"):
                extra = {"CF-Mitigated": "challenge"}
                if self.path.endswith("json"):
                    body, mime = '{"rows":[{"sku":"placeholder"}]}', "application/json"
                else:
                    body = "<html><body><p>placeholder</p></body></html>"
            elif self.path == "/denied":
                status = 403
                body = """<html><title>Verify you are human</title><body>
                <noscript>Verification required</noscript>
                <script>fetch('/side-effect'); document.body.replaceChildren()</script>
                <img src="/asset"><a href="/next" rel="next"></a></body></html>"""
            elif self.path == "/invalid":
                body, mime = "{bad", "application/json"
            elif self.path == "/listing":
                body = """<main><a href="/detail/1">1</a><a href="/detail/2">2</a>
                <a href="https://outside.test/detail/3">3</a><a href="/detail/4?token=private">4</a>
                <a href="/detail/1">1 again</a></main>"""
            elif self.path.startswith("/detail/"):
                body = f"<h1>Product {self.path[-1]}</h1>" + (
                    "<b>USD 10</b>" if self.path == "/detail/1" else ""
                )
            elif self.path == "/app":
                body = """<html><body>Loading<script>
                fetch('/deny',{method:'POST'}).catch(()=>{});
                fetch('/private').catch(()=>{});
                fetch('/api/items?page=1').then(r=>r.json()).then(d=>{
                    document.body.innerHTML='<main><h1>'+d.items[0].name+'</h1></main>'
                });</script></body></html>"""
            elif self.path == "/catalog":
                body = '<script>fetch("/api/items?page=1")</script><a href="/demo.csv">Download</a>'
            elif self.path == "/demo.csv":
                body, mime = "id,name\n1,Quarry\n2,Turtle\n", "text/csv"
            elif self.path.startswith("/api/items?page="):
                page = int(self.path[-1])
                body = json.dumps({"items": [{"id": page, "name": f"item {page}"}], "has_next": page < 2})
                mime = "application/json"
            elif self.path in ("/p1", "/p2"):
                i = int(self.path[-1])
                body = f"""<html><head><title>Index</title><base href="/shop/"></head><body>
                <main><div class="product"><a href="sku{i}?token=hidden"><b>Book {i}</b></a></div>
                <li class="next"><a href="/p{3 - i}">Next</a></li></main></body></html>"""
            else:
                status, body = 404, ""
            data = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            for k, v in extra.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}", hits
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


async def test_small_catalog_schemas_and_validated_dispatch():
    def size(tools):
        return len(json.dumps([t.model_dump(mode="json", exclude_none=True) for t in tools]))

    compact, full = await mcp.list_tools(), await specialists.list_tools()
    assert size(compact) < size(full) / 10
    assert set((await find_tools())["available"]) == {t.name for t in full}
    assert (await find_tools("excel"))["matches"][0]["name"] == "extract_spreadsheet_files"
    summary = await find_tools(name="acquire_discovered_resources")
    assert set(summary["input"]["required"]) == {"request", "output_dir"}
    assert "FrontierRequest" in summary["more_definitions"]
    nested = await find_tools(name="acquire_discovered_resources", definition="FrontierRequest")
    assert "url" in nested["schema"]["required"]
    assert (await run_tool("__dict__", {}))["status"] == "unknown_tool"
    assert (await run_tool("discover_site", {"request": {}, "typo": 1}))["unknown"] == ["typo"]
    bad = await run_tool("discover_site", {"request": {"url": "file:///private?token=hidden"}})
    assert bad["status"] == "invalid_arguments" and "hidden" not in str(bad)
    recipe = await run_tool(
        "compile_api_recipe",
        {"operation": {"id": "test", "url": "https://example.org/data", "effect": "read"}},
    )
    assert recipe["source_operation_id"] == "test"


async def test_pagination_provenance_scope_and_local_reads(server):
    url, hits = server
    result = await scrape(
        url + "/p1",
        row=".product",
        fields={"name": "b", "url": "a::attr(href)"},
        max_pages=5,
        allow_private=True,
    )
    assert result["pages"] == 2 and result["stop"] == "pagination_loop"
    assert result["sections"]["records"] == 2
    assert "hidden" not in json.dumps(result)
    assert result["preview"]["records"][0]["url"].startswith(url + "/shop/sku1")
    previous = hits.copy()
    rid = result["run_id"]
    assert (await read_result(rid, "records", limit=1))["next_offset"] == 1
    assert (await read_result(rid, "records", contains="book 2", fields=["name"]))["rows"] == [
        {"name": "Book 2"}
    ]
    assert (await read_result(rid, "pages"))["rows"][1]["ranges"]["records"] == {"offset": 1, "rows": 1}
    assert hits == previous
    assert (await read_result(rid, "../../request.json"))["status"] == "unknown_section"
    with pytest.raises(ValueError):
        await read_result("../secret")
    assert (await scrape(url + "/p1", row=".absent", allow_private=True))["status"] == "no_match"


async def test_policy_and_invalid_sources(server):
    url, hits = server
    assert (await scrape(url + "/p1"))["stop"] == "address_rejected"
    for endpoint, expected in [
        ("moved", "robots_disallow"),
        ("exit", "out_of_scope"),
        ("blocked", "challenge"),
        ("invalid", "invalid_source_or_selection"),
    ]:
        result = await scrape(f"{url}/{endpoint}", allow_private=True)
        assert result["stop"] == expected
        assert "hide" not in str(result)
    assert not hits["/private"] and not hits["/cf_chl"]


async def test_blocked_batch_defers_remaining_host_requests(server):
    base, hits = server
    before = hits.copy()
    result = await scrape_batch(urls=[base + "/blocked", base + "/detail/after-block"], allow_private=True)
    assert hits["/blocked"] == before["/blocked"] + 1
    assert hits["/detail/after-block"] == before["/detail/after-block"]
    assert result["pending_count"] == 2 and result["status"] == "failed"
    pending = (await read_result(result["run_id"], "pending"))["rows"]
    assert [item["reason"] for item in pending] == ["challenge", "challenge"]
    assert [item["deferred"] for item in pending] == [False, True]


async def require_browser():
    async_api = pytest.importorskip("playwright.async_api")
    async with async_api.async_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip("Browser binary not installed")


async def test_always_displays_denied_html_in_isolation(server):
    await require_browser()
    base, hits = server
    before = hits.copy()
    result = await scrape(base + "/denied", render="always", max_pages=2, allow_private=True)
    assert result["status"] == "failed" and result["stop"] == "challenge"
    assert result["pages"] == 0 and "run_id" not in result
    assert result["errors"][0]["status_code"] == 403
    assert result["rendering"]["engine"] in ("chromium", "obscura")
    assert result["rendering"]["error_view"] == {
        "mode": "offline",
        "status_code": 403,
        "has_visible_text": True,
    }
    assert "Verification required" not in str(result)
    assert hits - before == Counter({"/robots.txt": 1, "/denied": 1})


@pytest.mark.parametrize("kind", ["json", "html"])
async def test_forced_render_rejects_header_only_access_responses(server, kind):
    await require_browser()
    base, hits = server
    before = hits.copy()
    path = "/flagged/" + kind
    result = await scrape(base + path, render="always", allow_private=True, use_memory=False)
    assert result["stop"] == "challenge" and result["pages"] == 0
    assert result["errors"][0]["status_code"] == 200
    assert result["rendering"]["challenge_stage"] == "document_response"
    assert result["rendering"]["documents_rendered"] == 0
    assert "run_id" not in result and "placeholder" not in json.dumps(result)
    assert hits - before == Counter({"/robots.txt": 1, path: 1})


async def test_render_timeout_preserves_an_existing_access_stop(server, monkeypatch):
    from magic_scraper.pages import reader

    async def timeout(*args, **kwargs):
        raise TimeoutError("sensitive browser detail")

    await require_browser()
    monkeypatch.setattr(reader, "render_page", timeout)
    base, hits = server
    before = hits.copy()
    result = await scrape(base + "/blocked", render="always", allow_private=True, use_memory=False)
    assert result["stop"] == "challenge" and result["pages"] == 0
    assert result["errors"][0]["status_code"] == 200
    assert result["errors"][0]["error"] == "TimeoutError"
    assert result["rendering"]["challenge_stage"] == "document_response"
    assert "sensitive browser detail" not in json.dumps(result)
    assert hits - before == Counter({"/robots.txt": 1, "/blocked": 1})


async def test_always_reports_failed_launch_before_fetch(server, monkeypatch):
    from magic_scraper import page_scrape

    async def unavailable(self):
        raise RuntimeError("private browser diagnostic")

    monkeypatch.setattr(page_scrape.BrowserRuntime, "__aenter__", unavailable)
    base, hits = server
    before = hits.copy()
    result = await scrape(base + "/detail/7", render="always", allow_private=True)
    assert result["status"] == "failed" and result["stop"] == "browser_start_failed"
    assert result["requests"] == 0 and hits == before
    assert "private browser diagnostic" not in str(result)
    assert "run_id" not in result


async def test_always_renders_static_html(server):
    await require_browser()
    base, hits = server
    before = hits.copy()
    result = await scrape(base + "/detail/7", render="always", allow_private=True)
    assert result["rendering"]["engine"] == result["engine"]
    assert result["engine"] in ("chromium", "obscura")
    assert result["preview"]["text"] == ["Product 7"]
    assert hits["/detail/7"] == before["/detail/7"] + 1


async def test_shell_renders_through_governed_get_only_transport(server):
    await require_browser()
    url, hits = server
    result = await scrape(url + "/app", allow_private=True)
    assert result["engine"] in ("obscura", "chromium"), result
    assert result["preview"]["text"] == ["item 1"]
    assert result["sections"]["network_records"] == 1
    assert not hits["/private"] and not hits["POST"]
    assert result["requests"] == 3


def parse(body, mime="text/html", **kwargs):
    return extract_page(body, "https://x.test/", {"content-type": mime}, selectors("", {}, ""), **kwargs)


def test_html_multiple_tables_embedded_and_selectorless():
    data = """<script type="application/ld+json">{"@graph":[{"name":"One"}]}</script>
    <script id="__NEXT_DATA__" type="application/json">{"props":{"items":[{"n":1},{"n":2}]}}</script>
    <table><tr><th>col</th><th>col</th></tr><tr><td>A</td><td>B</td></tr></table>
    <table><tr><td>C</td></tr></table>"""
    sections = parse(data).sections
    assert sections["json_ld"] == [{"name": "One"}]
    assert sections["embedded_records"] == [{"n": 1}, {"n": 2}]
    assert sections["table_1"] == [{"col": "A", "col_2": "B"}]
    assert sections["table_2"] == [{"column_1": "C"}]
    rows = parse("<main>" + "".join(f"<article><h2>Item {i}</h2></article>" for i in range(5)) + "</main>")
    assert len(rows.sections["records"]) == 5
    assert rows.method == "repeated_elements"


@pytest.mark.parametrize(
    "mime,text,expected",
    [
        (
            "application/atom+xml",
            '<feed xmlns="urn:atom"><entry><title>T</title><link href="/item"/></entry></feed>',
            [{"title": "T", "link": "https://x.test/item"}],
        ),
        (
            "application/rss+xml",
            "<rss><channel><item><title>News</title></item></channel></rss>",
            [{"title": "News"}],
        ),
        ("text/csv", 'a,a,b\n1,2,"3\n4"\n', [{"a": "1", "a_2": "2", "b": "3\n4"}]),
        ("text/tab-separated-values", "a\tb\n1\t2\n", [{"a": "1", "b": "2"}]),
        ("application/x-ndjson", '{"n":1}\n{"n":2}', [{"n": 1}, {"n": 2}]),
        ("application/json", '{"items":[{"ok":true}]}', [{"ok": True}]),
    ],
)
def test_formats(mime, text, expected):
    assert parse(text, mime).sections["records"] == expected


def test_ambiguous_json_requires_explicit_path():
    body = '{"items":[{"x":1}],"rows":[{"y":2}]}'
    assert "document" in parse(body, "application/json").sections
    assert parse(body, "application/json", row_path="/rows").sections["records"] == [{"y": 2}]


async def test_oversize_reply_is_losslessly_pageable():
    data = {"many": [{"big": "é" * 30000, "password": "hide"}, {"id": 2}]}
    rid = store.tool_reply("test", data)["run_id"]
    pieces, cursor = [], {}
    while True:
        reply = await read_result(rid, "many", **cursor)
        pieces.append(reply["json_fragment"])
        if "next_char_offset" not in reply:
            break
        cursor = dict(offset=reply["next_offset"], char_offset=reply["next_char_offset"])
    assert json.loads("".join(pieces)) == {"big": "é" * 30000, "password": "[REDACTED]"}
    assert (await read_result(rid, "many", offset=reply["next_offset"]))["rows"] == [{"id": 2}]


async def completed(rid):
    async with asyncio.timeout(20):
        while (result := await collection_job(rid))["status"] == "running":
            await asyncio.sleep(0.05)
    return result


async def test_background_job_paginates_downloads_and_reuses_checkpoint(server):
    url, hits = server
    rid = (await collect_site(url + "/catalog", allow_private=True))["run_id"]
    result = await completed(rid)
    assert result["status"] == "complete", result
    assert not result["whole_site_complete"]
    api = next(k for k in result["sections"] if k.startswith("api_") and k.endswith("_dataset"))
    assert [x["id"] for x in (await read_result(rid, api))["rows"]] == [1, 2]
    assert any(k.startswith("delimited_") for k in result["sections"])
    before = hits.copy()
    assert (await collection_job(rid, "resume"))["status"] == "running"
    second = await completed(rid)
    assert second["requests_this_run"] == 0 and second["status"] == "complete"
    assert before == hits


async def test_cancel_before_request_and_resume(server):
    url, _ = server
    rid = (await collect_site(url + "/catalog", allow_private=True, files=False))["run_id"]
    assert (await collection_job(rid, "cancel"))["status"] == "cancelled"
    assert (await collection_job(rid, "resume"))["status"] == "running"
    assert (await completed(rid))["status"] == "complete"


async def test_batch_from_links_deduplicates_scopes_and_tracks_partial_fields(server):
    url, hits = server
    listing = await scrape(url + "/listing", allow_private=True)
    result = await scrape_batch(
        from_run=listing["run_id"],
        link_contains="/detail/",
        fields={"name": "h1", "price": "b"},
        allow_private=True,
    )
    assert result["processed"] == 2 and result["populated"] == {"name": 2, "price": 1}
    assert result["preview"][1] == {"name": "Product 2", "price": None}
    sources = (await read_result(result["run_id"], "sources"))["rows"]
    assert sources[1]["records"]["offset"] == 1
    assert (await read_result(sources[1]["run_id"], "records"))["rows"] == result["preview"][1:]
    assert hits["/detail/1"] == 1 and not any("/detail/4" in k for k in hits)
    links = [url + "/detail/1", url + "/detail/1", url + "/missing"]
    first = await scrape_batch(urls=links, limit=1, allow_private=True)
    assert first["next_offset"] == 1 and first["unique"] == 2
    second = await scrape_batch(urls=links, offset=first["next_offset"], allow_private=True)
    assert second["status"] == "failed"
    assert (await read_result(second["run_id"], "sources"))["rows"][0]["stop"] == "not_found"


async def test_saved_result_detects_same_size_change(server):
    url, _ = server
    rid = (await scrape(url + "/listing", allow_private=True))["run_id"]
    p = store.run_path(rid) / "links.jsonl"
    p.write_bytes(p.read_bytes().replace(b"detail", b"edited"))
    with pytest.raises(ValueError, match="changed"):
        await read_result(rid, "links")
    with pytest.raises(ValueError, match="changed"):
        await scrape_batch(from_run=rid, link_contains="/edited/", allow_private=True)


def test_metadata_and_nonvisible_content():
    page = parse("""<html><head><meta property="og:image" content="/cover.png"></head>
                  <body><main><div style="display: none">Skip</div><h1>Welcome</h1></main></body></html>""")
    assert page.sections["metadata"] == [{"name": "og:image", "content": "https://x.test/cover.png"}]
    assert page.sections["text"] == ["Welcome"]
    assert parse('{"id":4,"n":"X"}', "application/json").sections["records"] == [{"id": 4, "n": "X"}]


def test_repeated_header_output_limit():
    from magic_scraper.page_scrape import bounded_sections

    page = parse("a,a,a_2\n1,2,3\n4,5,6\n7,8,9\n", "text/csv")
    assert len(page.sections["records"][0]) == 3
    assert bounded_sections(page, 45) == 0
    assert len(page.sections["records"]) == 1
    assert "extraction_output_limit" in page.warnings


async def test_compact_stdio_entry_point(tmp_path):
    import sys
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    # Exercise the installed launcher when present or the package module in a source-only test environment.
    executable = Path(sys.executable).parent / "magic-scraper-mcp"
    if executable.is_file():
        params = StdioServerParameters(command=str(executable), args=["--compact"], cwd=str(tmp_path))
    else:
        params = StdioServerParameters(command=sys.executable, args=["-m", "magic_scraper.keychain"])
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        catalog = await session.list_tools()
        assert {
            "scrape",
            "scrape_batch",
            "read_result",
            "collect_site",
            "collection_job",
            "find_tools",
            "run_tool",
        } == {t.name for t in catalog.tools}
        call = await session.call_tool("find_tools", {"query": "Excel"})
        assert not call.isError
        assert call.structuredContent["matches"][0]["name"] == "extract_spreadsheet_files"
        recipe = await session.call_tool(
            "run_tool",
            {
                "name": "compile_api_recipe",
                "arguments": {"operation": {"id": "source", "url": "https://demo.test/", "effect": "read"}},
            },
        )
        assert recipe.structuredContent["source_operation_id"] == "source"
