"""Offline reproductions of failures found by the compact MCP live benchmark."""

from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading

import httpx
import pytest

from magic_scraper import keychain_results as store
from magic_scraper.keychain import read_result, scrape, scrape_batch
from magic_scraper.page_extract import extract_page, selectors
from magic_scraper.page_sources import network_datasets
from magic_scraper.page_scrape import index_network_sections, scrape_pages
from magic_scraper.models import DiscoveryRequest
from magic_scraper.transport import Transport


@pytest.fixture(autouse=True)
def isolate_results(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "ROOT", tmp_path / "runs")


def parse(text, mime="text/html", url="https://example.test/"):
    return extract_page(text, url, {"content-type": mime}, selectors("", {}, ""))


def test_grouped_columns_spans_repeated_headers_and_notes():
    t = parse("""<table><caption>Employment</caption><thead>
    <tr><th rowspan="2">Area</th><th colspan="2">Adjusted</th></tr>
    <tr><th>2025</th><th>2026</th></tr></thead>
    <tbody><tr><th colspan="3">West</th></tr>
    <tr><th rowspan="2">Port</th><td>20</td><td>24</td></tr>
    <tr><td>7</td><td>9</td></tr>
    <tr><th>Area</th><th>2025</th><th>2026</th></tr></tbody>
    <tfoot><tr><td>preliminary</td></tr></tfoot></table>""")
    assert t.sections["records"] == [
        {"Area": "Port", "Adjusted / 2025": "20", "Adjusted / 2026": "24", "_group": "West"},
        {"Area": "Port", "Adjusted / 2025": "7", "Adjusted / 2026": "9", "_group": "West"},
    ]
    assert t.sections["tables"][0]["notes"] == ["preliminary"]
    assert (
        "table_1_invalid_or_excessive_spans"
        in parse("<table><tr><td colspan=99999>X</td></tr></table>").warnings
    )


def test_forum_items_are_one_story_each():
    p = parse("""<table><tr class="athing" id="87"><td class="titleline"><a href="/a">A</a></td></tr>
    <tr><td class="subtext"><a class="hnuser">example</a> 3 points 1 comment</td></tr>
    <tr><td><a rel="next" href="/page2">More</a></td></tr></table>""")
    assert p.next_url == "https://example.test/page2"
    assert p.sections["records"] == [
        dict(
            id="87", title="A", url="https://example.test/a", author="example", points=3, comments=1, age=None
        )
    ]


def test_form_with_results_and_multiple_links_per_record():
    cards = "".join(
        f'<li><a class="item" href="/{i}">News {i}</a><a class="item" href="/org{i}">Org {i}</a></li>'
        for i in range(4)
    )
    html = f'<main><form><select><option>Filter</option></select><div id="js-results"><ul>{cards}</ul></div><nav><a href="?page=2">Next page : 2 of 7,096</a></nav></form></main>'
    page = parse(html)
    assert page.next_url == "https://example.test/?page=2"
    assert page.sections["records"][1] == {
        "item": "News 1",
        "item_link": "https://example.test/1",
        "item_2": "Org 1",
        "item_link_2": "https://example.test/org1",
    }


@pytest.mark.parametrize(
    "message",
    [
        "Search Temporarily Unavailable",
        "Couldn't load companies. Check your connection and reload to try again.",
    ],
)
def test_failed_search_is_not_a_directory_of_filters(message):
    html = (
        "<main><ul>"
        + "".join(f"<li><span>Filter {i}</span></li>" for i in range(10))
        + f"</ul><p>{message}</p></main>"
    )
    page = parse(html)
    assert "records" not in page.sections
    assert "search_service_unavailable" in page.warnings
    assert (
        "records"
        not in parse('<script type="application/ld+json">{"@type":"SearchResultsPage"}</script>').sections
    )


def test_xml_series_and_feed_metadata():
    page = parse(
        '<rates><day time="today"><rate code="A" rate="1.00"/><rate code="B" rate="2.50"/></day></rates>',
        "application/xml",
    )
    assert page.sections["records"] == [
        dict(time="today", code="A", rate="1.00"),
        dict(time="today", code="B", rate="2.50"),
    ]
    feed = parse(
        """<feed xmlns:m="urn:meta"><link rel="next" href="/next"/><entry><title>A</title>
    <m:Year Value="2026"/><m:Creation Date="2026-01-02"/><link href="/law"/></entry></feed>""",
        "application/atom+xml",
    )
    assert feed.next_url.endswith("/next")
    assert feed.sections["records"] == [
        dict(title="A", Year="2026", Creation="2026-01-02", link="https://example.test/law")
    ]


def test_data_catalog_exposes_only_declared_public_resources():
    view = dict(
        id="abcd-1234",
        isPrivate=False,
        resourceUrl="/resource/abcd-1234.json",
        columns=[{"fieldName": "region", "name": "Region", "dataTypeName": "text"}],
    )

    def catalog():
        state = json.dumps(dict(view=view, internal="omit_me"))
        ld = json.dumps(
            {"@type": "Dataset", "distribution": [{"contentUrl": "/download.csv", "encodingFormat": "CSV"}]}
        )
        return parse(
            f'<script>var initialState = {state};</script><script type="application/ld+json">{ld}</script>'
        ).sections

    printed = catalog()
    assert printed["columns"] == [{"field": "region", "label": "Region", "type": "text"}]
    assert printed["downloads"][0]["url"] == "https://example.test/download.csv"
    assert "omit_me" not in str(printed) and "records" not in printed
    view["isPrivate"] = True
    assert "datasets" not in catalog()
    view.update(isPrivate=False, resourceUrl="https://other.test/resource/abcd-1234.json")
    assert "datasets" not in catalog()


def test_standings_do_not_include_seasons_or_override_user_selection():
    for explicit in (False, True):
        page = parse("<title>Standings</title>")
        page.records("css" if explicit else "repeated_elements", [{"label": "legend"}])
        rows = [{"season": i} for i in range(4)] + [{"team": "X"}, {"team": "Y"}]
        sources = [dict(row_path="/seasons", rows=4, offset=0), dict(row_path="/standings", rows=2, offset=4)]
        network_datasets(page, "https://example.test/standings", sources, rows, explicit=explicit)
        assert page.sections["records"] == ([{"label": "legend"}] if explicit else rows[4:])
        assert page.sections["response_1"] == rows[:4]
        assert page.sections["response_2"] == rows[4:]
        index_network_sections(page, 1, 5)
        assert page.sections["response_2"] == rows[:4]
        assert page.sections["response_3"] == rows[4:]
        assert [s["offset"] for s in sources] == [5, 9]


async def mocked(handler, url="https://example.test/"):
    policy = DiscoveryRequest(url=url, allow_private=True, delay=0, max_pages=4)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await scrape_pages(policy, transport=Transport(policy, client=client))


async def test_htmx_pagination_header_is_not_forwarded_on_redirect():
    seen = []

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        seen.append((req.url.path, req.headers.get("hx-request")))
        if req.url.path == "/":
            body = '<main>first<button hx-get="/fragment">Show more</button></main>'
        elif req.url.path == "/fragment":
            return httpx.Response(302, headers={"location": "/second"})
        else:
            body = "<main>second</main>"
        return httpx.Response(200, text=body, headers={"content-type": "text/html"})

    result = await mocked(handler)
    assert result["pages"] == 2 and seen == [("/", None), ("/fragment", "true"), ("/second", None)]


async def test_numbered_api_field_projection_and_stale_page():
    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        n = min(int(req.url.params.get("page", "1")), 2)
        assert req.url.params.get("format") == "json"
        return httpx.Response(200, json=[dict(page=n, pages=4), [{"id": n, "nested": {"a/b": [n, 3]}}]])

    result = await mocked(handler, "https://example.test/?format=json")
    assert result["pages"] == 2 and result["stop"] == "page_number_mismatch"
    read = await read_result(result["run_id"], "records", fields=["id", "/nested/a~1b/0", "/missing"])
    assert read["rows"] == [{"id": 1, "/nested/a~1b/0": 1}, {"id": 2, "/nested/a~1b/0": 2}]


@pytest.fixture(scope="module")
def website():
    hits = Counter()

    class Site(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, body, mime="text/html", status=200):
            self.send_response(status)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            if status == 307:
                self.send_header("Location", "/other")
            self.end_headers()
            self.wfile.write(body.encode())

        def do_POST(self):
            hits["POST " + self.path] += 1
            self.rfile.read(int(self.headers["content-length"]))
            if self.path == "/query":
                self.reply('{"Jobs":[{"name":"A"}],"facets":[{},{}]}', "application/json")
            else:
                self.reply("", "text/plain", 307)

        def do_GET(self):
            hits[self.path] += 1
            root = f"http://127.0.0.1:{self.server.server_port}"
            if self.path == "/robots.txt":
                self.reply(f"User-agent: *\nDisallow: /denied\nSitemap: {root}/map", "text/plain")
            elif self.path == "/search":
                self.reply("""<html><body><div id="search-results"></div><script>
                function post(url, data, mime='application/json') {
                  return fetch(url,{method:'POST',body:JSON.stringify(data),headers:{'Content-Type':mime}}).catch(()=>{})
                }
                post('/query',{q:'a'});post('/extra',{});post('/query?suffix=1',{});
                post('/denied',{});post('/move',{});post('/query',{},'text/plain');
                post('/graphql',{query:'mutation { change }'});
                </script></body></html>""")
            elif self.path == "/map":
                locs = [
                    root + "/company/a",
                    root + "/company/hub/a",
                    root + "/company/b",
                    root + "/company/a",
                    "https://outside.test/company/c",
                    root + "/company/z?token=x",
                ]
                self.reply(
                    "<urlset>" + "".join(f"<url><loc>{x}</loc></url>" for x in locs) + "</urlset>",
                    "application/xml",
                )
            elif self.path == "/grid":
                self.reply("""<script type="application/json">{"datatables":{"grid":{"serverSide":true,"datatable_selector":"#t","ajax":{"type":"GET"},"deferLoading":3}}}</script>
                <table><tr><th>Legend</th></tr><tr><td>A</td></tr><tr><td>B</td></tr></table>
                <table class="dataTable" id="t"><thead><tr><th>Id</th><th>Type</th><th>Unit</th></tr></thead>
                <tbody><tr><td id="n">1</td><td style="display:none">Main</td><td>USD</td></tr></tbody></table>
                <div id="t_paginate"><a class="next" href="#" onclick="document.getElementById('n').innerText++;return false">Next</a></div>""")
            elif self.path == "/unavailable":
                self.reply("<p>Couldn't load companies. Check your connection and reload to try again.</p>")
            else:
                self.reply("<h1>" + self.path + "</h1>")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", hits
    server.shutdown()
    server.server_close()
    thread.join()


async def test_saved_sitemap_field_is_scoped_and_depth_filtered(website):
    url, hits = website
    offline = await scrape(url + "/unavailable", allow_private=True)
    assert offline["status"] == "no_match" and offline["sitemaps"] == [url + "/map"]
    site = await scrape(url + "/map", allow_private=True)
    out = await scrape_batch(
        from_run=site["run_id"],
        link_field="loc",
        link_path="/company/*",
        fields={"name": "h1"},
        allow_private=True,
    )
    assert out["matched"] == 3 and out["unique"] == 2
    assert out["preview"] == [{"name": "/company/a"}, {"name": "/company/b"}]
    assert hits["/company/a"] == 1 and not hits["/company/hub/a"]


async def require_browser():
    api = pytest.importorskip("playwright.async_api")
    async with api.async_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip("Browser binary not installed")


async def test_declared_search_never_sends_other_requests_or_follows_post_redirect(website):
    await require_browser()
    url, hits = website
    out = await scrape(
        url + "/search",
        allow_private=True,
        allowed_read_posts=[url + p for p in ("/query", "/denied", "/move", "/graphql")],
    )
    assert out["preview"]["records"] == [{"name": "A"}], out
    assert {k: v for k, v in hits.items() if k.startswith("POST ")} == {"POST /query": 1, "POST /move": 1}
    assert not hits["/other"]
    assert any(d["reason"] == "post_redirect" for d in out["diagnostics"])


async def test_grid_keeps_hidden_columns_and_advances_in_place(website):
    await require_browser()
    url, _ = website
    out = await scrape(url + "/grid", max_pages=4, allow_private=True)
    assert out["pages"] == 3, out
    assert out["preview"]["records"] == [dict(Id=str(i), Type="Main", Unit="USD") for i in range(1, 4)]
    assert [p["offset"] for p in (await read_result(out["run_id"], "pagination"))["rows"]] == [0, 1, 2]


def test_matching_caption_outweighs_unrelated_larger_summary_table():
    page = parse("""<title>List of States by population - Index</title>
    <table><caption>States by population</caption><tr><th>State</th></tr><tr><td>X</td></tr></table>
    <table><caption>Regional breakdown</caption><tr><th>Area</th></tr>
    <tr><td>North</td></tr><tr><td>South</td></tr></table>""")
    assert page.sections["records"] == [{"State": "X"}]
    assert [info["selected"] for info in page.sections["tables"]] == [True, False]
