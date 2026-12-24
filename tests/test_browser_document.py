"""Observed network behavior of the forced Chromium path on a loopback origin."""

import asyncio
import gzip
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from magic_scraper import keychain_results
from magic_scraper.keychain import read_result, scrape


@pytest.fixture
async def origin(tmp_path, monkeypatch):
    api = pytest.importorskip("playwright.async_api")
    async with api.async_playwright() as pw:
        if not Path(pw.chromium.executable_path).is_file():
            pytest.skip("Chromium not installed")
    monkeypatch.setattr(keychain_results, "ROOT", tmp_path / "runs")
    hits = []
    http_calls = []
    client = httpx.AsyncClient.send

    async def observed(self, request, **kw):
        http_calls.append(request.url.path)
        return await client(self, request, **kw)

    monkeypatch.setattr(httpx.AsyncClient, "send", observed)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            hits.append((self.path, self.headers))
            status, content, extra = 200, "text/html", {}
            if self.path == "/robots.txt":
                body, content = b"User-agent: *\nDisallow: /excluded\n", "text/plain"
            elif self.path == "/start":
                extra["Set-Cookie"] = "edition=seven; SameSite=Lax; Path=/"
                extra["Content-Encoding"] = "gzip"
                body = gzip.compress(b"""<main><p>pending</p></main>
                  <script>if(navigator.cookieEnabled && document.cookie.includes('edition=seven')){
                    document.cookie='language=en; SameSite=Lax; Path=/';
                    document.querySelector('p').textContent='ready';
                  }</script><a rel="next" href="/second">Next</a>""")
            elif self.path == "/second":
                body = b"<main><p>done</p></main>"
            elif self.path == "/navigation":
                body = b"""<script>location.replace('/other')</script>"""
            elif self.path == "/frame":
                body = b"""<main><p>ready</p></main><iframe src="/other"></iframe>"""
            elif self.path == "/busy":
                body = b"""<main><p>ready</p></main><script>
                fetch('/slow'); fetch('/queued');
                </script><a rel="next" href="/second">Next</a>"""
            elif self.path == "/detail":
                body = b"""<div id="search-results"></div>
                <script type="application/ld+json">{"@type":"Product","sku":"LM-42",
                "offers":{"price":"4.38","availability":"OutOfStock"}};</script>"""
            elif self.path == "/json":
                body, content = json.dumps({"items": [{"qty": 19}]}).encode(), "application/json"
            elif self.path == "/oversize":
                body = b"<html>" + b"x" * 3000 + b"</html>"
            elif self.path == "/move":
                body, status, extra = b"", 302, {"Location": "/excluded"}
            elif self.path == "/change":
                body, status, extra = b"", 301, {"Location": "/json"}
            elif self.path == "/foreign":
                body, status, extra = (
                    b"",
                    302,
                    {"Location": f"http://localhost:{self.server.server_port}/leak"},
                )
            elif self.path == "/js-verify":
                body = b"""<main></main><script>
                    document.querySelector('main').textContent = ['Verify', 'you are human'].join(' ');
                </script>"""
            elif self.path == "/verify":
                body, status = b'<title>Verify you are human</title><script>fetch("/leak")</script>', 403
            elif self.path == "/shell":
                body = b"""<main><p>pending</p></main><script>
                    fetch('/excluded'); fetch('/json').then(r=>r.json()).then(r=>{
                    document.querySelector("p").textContent=r.items[0].qty
                    })</script>"""
            else:
                body = b"<p>unexpected</p>"
            self.send_response(status)
            self.send_header("Content-Type", content + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for key, val in extra.items():
                self.send_header(key, val)
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.03}, daemon=True)
        thread.start()
        try:

            async def run(path, **kw):
                return await scrape(
                    f"http://127.0.0.1:{server.server_port}" + path,
                    render="always",
                    allow_private=True,
                    use_memory=False,
                    **kw,
                )

            yield run, hits, http_calls
        finally:
            server.shutdown()
            thread.join()


async def test_document_is_native_once_and_js_cookies_survive_pagination(origin):
    run, hits, http_calls = origin
    result = await run("/start", row="main", fields={"state": "p"}, max_pages=2)
    assert result["status"] == "ok", result
    assert result["rendering"]["document_requests"] == result["rendering"]["documents_rendered"] == 2
    assert result["rendering"]["length_checks"] == {"unverified_encoded": 1, "matched": 1}
    assert http_calls == ["/robots.txt"]
    assert [h[0] for h in hits] == ["/robots.txt", "/start", "/second"]
    assert hits[1][1]["Sec-Fetch-Dest"] == "document"
    assert "MagicScraper" in hits[1][1]["User-Agent"]
    assert "language=en" in hits[2][1]["Cookie"]
    rows = (await read_result(result["run_id"], section="records", verify_full=True))["rows"]
    assert rows == [{"state": "ready"}, {"state": "done"}]
    await run("/json")
    assert hits[-1][1].get("Cookie") is None


@pytest.mark.parametrize(
    "path,stop,code",
    [
        ("/move", "robots_disallow", None),
        ("/foreign", "out_of_scope", None),
        ("/verify", "challenge", 403),
        ("/oversize", "truncated", 200),
    ],
)
async def test_stop_before_execution_or_unapproved_hop(origin, path, stop, code):
    run, hits, http_calls = origin
    result = await run(path, max_response_bytes=1024)
    assert result["stop"] == stop, result
    assert result["status"] == "failed" and result["errors"][0]["status_code"] == code
    assert http_calls == ["/robots.txt"] and [h[0] for h in hits] == ["/robots.txt", path]
    if stop == "challenge":
        assert result["rendering"]["challenge_stage"] == "document_response"
    assert result["rendering"]["documents_rendered"] == 0
    assert result["rendering"]["document_requests"] == 1
    assert "run_id" not in result


async def test_allowed_redirect_preserves_json_and_checks_budget(origin):
    run, hits, http_calls = origin
    result = await run("/change")
    assert result["preview"]["records"] == [{"qty": 19}], result
    assert result["rendering"]["document_requests"] == 2
    assert [h[0] for h in hits] == ["/robots.txt", "/change", "/json"]
    assert http_calls == ["/robots.txt"]
    result = await run("/change", max_requests=2)
    assert result["stop"] == "budget_exhausted" and result["requests"] == 2
    assert hits[-1][0] == "/change"


async def test_page_can_read_approved_resource_only(origin):
    run, hits, http_calls = origin
    result = await run("/shell", row="main", fields={"text": "p"})
    assert result["preview"]["records"] == [{"text": "19"}], result
    assert [h[0] for h in hits] == ["/robots.txt", "/shell", "/json"]
    assert http_calls == ["/robots.txt", "/json"]


@pytest.mark.parametrize("path", ["/navigation", "/frame"])
async def test_denied_secondary_document_does_not_leave_an_unresolved_navigation(origin, path):
    run, hits, http_calls = origin
    async with asyncio.timeout(12):
        result = await run(path, row="main", fields={"state": "p"})
    assert result["stop"] != "render_failed"
    assert "browser_additional_navigation:1" in result["warnings"]
    assert "browser_network_idle_timeout:1" not in result["warnings"]
    assert http_calls == ["/robots.txt"] and [h[0] for h in hits] == ["/robots.txt", path]
    if path == "/frame":
        assert result["preview"]["records"] == [{"state": "ready"}]
    else:
        assert result["status"] == "no_match"


async def test_pending_reads_stop_before_next_page(origin, monkeypatch):
    run, hits, http_calls = origin
    send = httpx.AsyncClient.send
    stopped = asyncio.Event()

    async def slow(self, request, **kwargs):
        if request.url.path == "/slow":
            try:
                await asyncio.sleep(30)
            finally:
                stopped.set()
        return await send(self, request, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", slow)
    result = await run("/busy", row="main", fields={"state": "p"}, max_pages=2)
    assert stopped.is_set() and http_calls == ["/robots.txt"]
    assert [h[0] for h in hits] == ["/robots.txt", "/busy", "/second"]
    assert result["preview"]["records"] == [{"state": "ready"}, {"state": "done"}]
    assert "browser_network_idle_timeout:1" in result["warnings"]


async def test_product_projection_survives_unrelated_empty_search(origin):
    run, _, _ = origin
    result = await run("/detail", want=["price", "sku", "availability"])
    assert result["status"] == "partial" and result["stop"] == "selection_read"
    assert "unpopulated_results_container" in result["warnings"]
    assert result["preview"]["records"] == [{"sku": "LM-42", "price": "4.38", "availability": "OutOfStock"}]


async def test_rendered_challenge_reports_stage_and_stops(origin):
    run, hits, http_calls = origin
    result = await run("/js-verify")
    assert result["stop"] == "challenge"
    assert result["rendering"]["challenge_stage"] == "rendered_dom"
    assert http_calls == ["/robots.txt"]
    assert [entry[0] for entry in hits] == ["/robots.txt", "/js-verify"]
    assert "run_id" not in result
