"""Tests for hydration mining, sniper schema extraction, recipe memory, delta mode, actions, and HTTP-replay pagination."""

from __future__ import annotations

from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading

import httpx
import pytest

from magic_scraper import keychain_results as store
from magic_scraper.keychain import read_result, scrape
from magic_scraper.models import DiscoveryRequest
from magic_scraper.page_extract import extract_page, selectors
from magic_scraper.page_delta import compute_delta
from magic_scraper.page_recipes import recall_recipe, record_recipe
from magic_scraper.page_scrape import scrape_pages
from magic_scraper.transport import Transport


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "ROOT", tmp_path / "keychain")


def _parse_html(html: str, url: str = "https://demo.test/page"):
    return extract_page(html, url, {"content-type": "text/html"}, selectors("", {}, ""))


async def _mock_scrape(handler, url: str, **kwargs):
    policy = DiscoveryRequest(url=url, allow_private=True, delay=0, max_pages=kwargs.pop("max_pages", 4))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await scrape_pages(policy, transport=Transport(policy, client=client), **kwargs)


def test_modern_framework_hydration_and_cms_api_links():
    rsc_chunk = json.dumps(
        '1a:{"products":[{"sku":"A1","name":"Bolt","price":"$12.00"},{"sku":"B2","name":"Nut","price":"$4.50"}]}\n'
    )
    rsc_html = f"""<html><head>
        <link rel="https://api.w.org/" href="/wp-json/">
        <link rel="alternate" type="application/json" href="/wp-json/wp/v2/posts">
        <link rel="alternate" type="application/json" href="https://outside.test/ignore.json">
    </head><body><script>self.__next_f.push([1, {rsc_chunk}])</script></body></html>"""
    rsc_page = _parse_html(rsc_html, "https://shop.test/parts")
    assert rsc_page.method == "embedded_json"
    assert len(rsc_page.sections["records"]) == 2
    assert rsc_page.sections["records"][0]["sku"] == "A1"
    assert [a["kind"] for a in rsc_page.sections["apis"]] == ["wp_json", "alternate_json"]

    nuxt_pool = [
        ["ShallowReactive", 1],
        {"items": 2},
        [3, 4],
        {"id": 5, "title": 6},
        {"id": 7, "title": 8},
        101,
        "Nuxt First",
        102,
        "Nuxt Second",
    ]
    nuxt_html = f'<html><body><script id="__NUXT_DATA__" type="application/json">{json.dumps(nuxt_pool)}</script></body></html>'
    nuxt_page = _parse_html(nuxt_html)
    assert nuxt_page.sections["records"] == [
        {"id": 101, "title": "Nuxt First"},
        {"id": 102, "title": "Nuxt Second"},
    ]

    apollo_state = {
        "ROOT_QUERY": {"__typename": "Query"},
        "Listing:1": {"__typename": "Listing", "name": "Loft", "rent": "$2,400"},
        "Listing:2": {"__typename": "Listing", "name": "Studio", "rent": "$1,650"},
    }
    apollo_html = f"<script>window.__APOLLO_STATE__ = {json.dumps(apollo_state)};</script>"
    apollo_page = _parse_html(apollo_html)
    assert apollo_page.sections["records"] == [
        {"name": "Loft", "rent": "$2,400"},
        {"name": "Studio", "rent": "$1,650"},
    ]

    rq_state = {
        "queries": [{"state": {"data": {"items": [{"code": "X", "score": 9}, {"code": "Y", "score": 8}]}}}]
    }
    rq_page = _parse_html(f"<script>window.__REACT_QUERY_STATE__ = {json.dumps(rq_state)};</script>")
    assert rq_page.sections["records"] == [{"code": "X", "score": 9}, {"code": "Y", "score": 8}]


async def test_sniper_schema_extraction_normalization_and_scorecard():
    html = """<html><body>
    <table><tr><th>Nav</th><th>Count</th></tr><tr><td>All</td><td>2</td></tr></table>
    <script id="__NEXT_DATA__" type="application/json">{
      "props": {
        "listings": [
          {"orgName": "Acme &amp; Co", "unitCost": "$1,250.50", "publishedAt": "Jan 5, 2026", "homepageUrl": "https://acme.test"},
          {"orgName": "Globex", "unitCost": "$890.00", "publishedAt": "2026/02/14", "homepageUrl": "https://globex.test"}
        ]
      }
    }</script></body></html>"""

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text=html, headers={"content-type": "text/html"})

    res = await _mock_scrape(
        handler,
        "https://market.test/vendors",
        want={"company": "text", "price": "currency", "posted": "date", "website": "url"},
        normalize=True,
    )
    assert res["status"] == "ok"
    assert res["sniper"]["selected_source"] == "embedded_records"
    assert res["sniper"]["completeness"] == 1.0
    assert res["preview"]["records"] == [
        {
            "company": "Acme & Co",
            "price": 1250.5,
            "price_currency": "USD",
            "posted": "2026-01-05",
            "website": "https://acme.test",
        },
        {
            "company": "Globex",
            "price": 890.0,
            "price_currency": "USD",
            "posted": "2026-02-14",
            "website": "https://globex.test",
        },
    ]
    assert res["quality"]["completeness"] == 1.0
    assert res["quality"]["source_tier"] == res["sniper"]["source_tier"]

    with pytest.raises(ValueError):
        await scrape("https://market.test/vendors", want={"x": "invalid_type"})


async def test_projection_handles_mixed_rows_and_keeps_integer_precision():
    value = 2**53 + 1

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, json=[{"count": str(value)}] * 21 + [None])

    result = await _mock_scrape(handler, "https://example.test/items", want={"count": "number"})
    assert result["preview"]["records"][0] == {"count": value}
    assert result["sections"]["records"] == 21
    assert result["sections"]["raw_records"] == 22


async def test_domain_recipe_fast_path_recall_and_self_healing_drift():
    api_alive = [True]
    hits = Counter()

    def handler(req: httpx.Request) -> httpx.Response:
        hits[req.url.path] += 1
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.path == "/api/v1/items":
            if api_alive[0]:
                return httpx.Response(200, json={"items": [{"id": 1, "name": "Fast", "price": 10}]})
            return httpx.Response(404)
        return httpx.Response(
            200,
            text="<html><body><table><tr><th>id</th><th>name</th><th>tier</th></tr>"
            "<tr><td>1</td><td>Healed</td><td>pro</td></tr></table></body></html>",
            headers={"content-type": "text/html"},
        )

    record_recipe(
        "https://cached.test/catalog",
        kind="html",
        method="browser_json",
        source_tier="api_json",
        rows=[{"id": 1, "name": "Fast", "price": 10}],
        api_url="https://cached.test/api/v1/items",
        row_path="/items",
    )

    reused = await _mock_scrape(handler, "https://cached.test/catalog")
    assert reused["recipe"]["reused"] is True
    assert reused["recipe"]["schema_drift"] is False
    assert reused["preview"]["records"] == [{"id": 1, "name": "Fast", "price": 10}]
    assert hits["/catalog"] == 0 and hits["/api/v1/items"] == 1

    api_alive[0] = False
    healed = await _mock_scrape(handler, "https://cached.test/catalog")
    assert healed["recipe"]["healed"] is True
    assert healed["recipe"]["schema_drift"] is True
    assert "price" in healed["recipe"]["dropped_fields"]
    assert "tier" in healed["recipe"]["added_fields"]
    assert healed["preview"]["records"] == [{"id": "1", "name": "Healed", "tier": "pro"}]
    assert hits["/catalog"] == 1


@pytest.mark.parametrize("other", ["/catalog/2?q=a", "/catalog/1?q=b", "/catalog/1?q=a#special"])
async def test_cached_api_is_scoped_to_the_requested_url(other):
    record_recipe(
        "https://cached.test/catalog/1?q=a",
        kind="html",
        method="browser_json",
        source_tier="api_json",
        rows=[{"id": 1}],
        api_url="https://cached.test/api/items/1",
        row_path="/items",
    )

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, json={"items": [{"id": 1 if req.url.path.startswith("/api/") else 2}]})

    result = await _mock_scrape(handler, "https://cached.test" + other)
    assert result["preview"]["records"] == [{"id": 2}]


def test_cached_api_does_not_replay_redaction_placeholders():
    url = "https://cached.test/catalog"
    record_recipe(
        url,
        kind="html",
        method="browser_json",
        source_tier="api_json",
        rows=[{"id": 1}],
        api_url="https://cached.test/api/items?token=example",
        row_path="/items",
    )
    assert not (recall_recipe(url) or {}).get("api_url")


def test_delta_ignores_json_property_order():
    path = store.start_run()
    prior = {"id": 1, "detail": {"value": 2, "code": 3}}
    store.save_index(path, {}, store.write_sections(path, {"records": [prior]}))
    current = {"detail": {"value": 2, "code": 3}, "id": 1}
    summary, changes = compute_delta([current], path.name, "id")
    assert summary["unchanged"] == 1 and not changes


async def test_cached_pagination_follows_has_next_through_all_pages():
    url = "https://cached.test/listing"
    record_recipe(
        url,
        kind="html",
        method="browser_json",
        source_tier="api_json",
        rows=[{"id": 1}],
        api_url="https://cached.test/api/items?page=1",
        row_path="/items",
    )

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        number = int(req.url.params["page"])
        return httpx.Response(200, json={"items": [{"id": number}], "has_next": number < 3})

    result = await _mock_scrape(handler, url)
    assert result["recipe"]["reused"] and result["pages"] == 3
    assert result["preview"]["records"] == [{"id": 1}, {"id": 2}, {"id": 3}]


async def test_incremental_delta_mode():
    version = [1]

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if version[0] == 1:
            rows = [{"id": 1, "price": 10}, {"id": 2, "price": 20}, {"id": 3, "price": 30}]
        else:
            rows = [{"id": 1, "price": 10}, {"id": 2, "price": 25}, {"id": 4, "price": 40}]
        return httpx.Response(200, json={"items": rows})

    run1 = await _mock_scrape(handler, "https://delta.test/items")
    version[0] = 2
    run2 = await _mock_scrape(
        handler,
        "https://delta.test/items",
        since_run=run1["run_id"],
        key_field="id",
    )
    assert run2["delta"] == {
        "since_run": run1["run_id"],
        "key_field": "id",
        "added": 1,
        "changed": 1,
        "removed": 1,
        "unchanged": 1,
    }
    assert (await read_result(run2["run_id"], "added_records"))["rows"] == [{"id": 4, "price": 40}]
    assert (await read_result(run2["run_id"], "changed_records"))["rows"] == [
        {"identity": "2", "before": {"id": 2, "price": 20}, "after": {"id": 2, "price": 25}}
    ]
    assert (await read_result(run2["run_id"], "removed_records"))["rows"] == [{"id": 3, "price": 30}]

    with pytest.raises(ValueError):
        await scrape("https://delta.test/items", render="off", actions=[{"kind": "click", "selector": "#go"}])


async def test_partial_read_does_not_report_unseen_rows_as_removed():
    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        page = int(req.url.params.get("page", 1))
        return httpx.Response(200, json={"items": [{"id": page}], "page": page, "pages": 2})

    url = "https://delta.test/items"
    baseline = await _mock_scrape(handler, url)
    result = await _mock_scrape(handler, url, max_pages=1, since_run=baseline["run_id"], key_field="id")
    assert result["stop"] == "page_limit"
    assert result["delta"]["removed"] is None and "removed_records" not in result["sections"]
    assert result["delta"]["unchanged"] == 1
    resumed = await _mock_scrape(handler, url, since_run=result["run_id"], key_field="id")
    assert resumed["delta"]["added"] is None and "added_records" not in resumed["sections"]


@pytest.mark.parametrize("rows", [[{"name": "absent"}], [{"id": 1}, {"id": 1}]])
def test_delta_reports_ambiguous_keys_instead_of_discarding_rows(rows):
    path = store.start_run()
    store.save_index(path, {}, store.write_sections(path, {"records": [{"id": 1}]}))
    summary, sections = compute_delta(rows, path.name, "id")
    assert summary["status"] == "unavailable"
    assert summary["reason"] in {"missing_key", "duplicate_key"}
    assert not sections


@pytest.fixture(scope="module")
def spa_server():
    hits = Counter()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            hits[self.path] += 1
            if self.path == "/robots.txt":
                body, mime = "User-agent: *\nAllow: /", "text/plain"
            elif self.path == "/spa":
                body = """<html><body><button id="load-tab" onclick="fetch('/api/items?page=1').then(r=>r.json()).then(d=>{document.getElementById('out').innerText=d.items[0].name})">Load</button><div id="out"></div></body></html>"""
                mime = "text/html"
            elif self.path == "/api/items?page=1":
                body = json.dumps({"items": [{"id": 1, "name": "Item 1"}], "has_next": True})
                mime = "application/json"
            elif self.path == "/api/items?page=2":
                body = json.dumps({"items": [{"id": 2, "name": "Item 2"}], "has_next": False})
                mime = "application/json"
            else:
                self.send_error(404)
                return
            raw = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}", hits
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


async def test_actions_and_browser_once_http_replay_pagination(spa_server):
    api = pytest.importorskip("playwright.async_api")
    async with api.async_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip("Browser binary not installed")
    base, hits = spa_server
    res = await scrape(
        base + "/spa",
        actions=[{"kind": "click", "selector": "#load-tab"}],
        max_pages=3,
        allow_private=True,
    )
    assert res["status"] == "ok"
    assert res["pages"] == 2
    assert res["preview"]["records"] == [
        {"id": 1, "name": "Item 1"},
        {"id": 2, "name": "Item 2"},
    ]
    assert hits["/api/items?page=1"] == 1
    assert hits["/api/items?page=2"] == 1
