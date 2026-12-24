"""Real browser capture retains missing responses and validates local replay."""

import json
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from magic_scraper.explore import ExploreRequest, explore
from test_error_links import contract


@pytest.mark.parametrize("status", [404, 410])
@pytest.mark.parametrize("via", ["body", "header"])
async def test_real_error_capture_and_checkpoint(tmp_path, monkeypatch, status, via):
    hits = Counter()
    document = contract(status)
    if via == "header":
        document["paths"]["/reports/{id}"]["get"]["responses"][str(status)]["links"]["archive"]["parameters"][
            "year"
        ] = "$response.header.X-Year"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            path = urlsplit(self.path).path
            hits[path] += 1
            code, media = 200, "application/json"
            if path == "/":
                media = "text/html"
                body = '<title>Recovery</title><div id="done"></div><script>(async()=>{await (await fetch("/reports/old")).json(); await (await fetch("/schema.json")).json(); document.querySelector("#done").textContent="ready";})()</script>'
            elif path == "/reports/old":
                code = status
                body = '{"year":2026}' if via == "body" else "{}"
            elif path == "/schema.json":
                body = json.dumps(document)
            else:
                code, body = 404, "{}"
            raw = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", media)
            self.send_header("Content-Length", str(len(raw)))
            if path == "/reports/old":
                self.send_header("X-Year", "2026")
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    base = f"http://127.0.0.1:{server.server_port}"
    document = json.loads(json.dumps(document).replace("https://publisher.test", base))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        req = ExploreRequest(
            url=base,
            browser="chromium",
            allow_private=True,
            respect_robots=False,
            delay=0,
            timeout=3,
            settle_timeout=0.2,
            max_states=2,
            max_actions=0,
            max_action_depth=0,
            max_seconds=30,
            max_requests=30,
            static_discovery=False,
            requests_dir=str(tmp_path / "private"),
        )
        _, report = await explore(req, tmp_path / "ui")
        nodes = [n for n in report["graph"]["nodes"] if n["kind"] == "openapi_link_binding"]
        assert len(nodes) == 1 and nodes[0]["attributes"]["result"]["urls"] == [base + "/archive/2026"]
        exchanges = [
            n
            for n in report["graph"]["nodes"]
            if n["kind"] == "openapi_exchange" and n["url"] == base + "/reports/old"
        ]
        assert len(exchanges) == 1 and exchanges[0]["attributes"]["exchange_summary"]["status"] == status
        before = dict(hits)

        async def forbidden(*args, **kwargs):
            raise AssertionError("Completed replay reopened browser")

        monkeypatch.setattr("magic_scraper.browser_runtime.BrowserRuntime.__aenter__", forbidden)
        summary, replay = await explore(req, tmp_path / "ui")
        assert summary["metrics"]["requests"] == 0 and dict(hits) == before
        assert [n for n in replay["graph"]["nodes"] if n["kind"] == "openapi_link_binding"] == nodes
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
