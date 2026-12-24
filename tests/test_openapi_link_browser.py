import json
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from magic_scraper.explore import ExploreRequest, explore
from test_openapi_link_discovery import fixture as fixture_source


@pytest.fixture
def fixture():
    return fixture_source.__wrapped__()


@pytest.mark.parametrize("via", ["body", "header"])
async def test_real_browser_joins_late_description_and_reuses_checkpoint(fixture, tmp_path, monkeypatch, via):
    hits = Counter()
    document = fixture["document"]
    if via == "header":
        document["components"]["pathItems"]["Export"]["get"]["responses"]["200"]["links"]["download"][
            "parameters"
        ]["name"] = "$response.header.X-File"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path = urlsplit(self.path).path
            hits[path] += 1
            status, media = 200, "application/json"
            if path == "/":
                media = "text/html"
                body = '<title>Runtime Link</title><div id="done"></div><script>(async()=>{await (await fetch("/api/exports/7")).json(); await (await fetch("/schema.json")).json(); document.querySelector("#done").textContent="ready";})()</script>'
            elif path == "/api/exports/7":
                body = '{"filename":"catalog.csv"}' if via == "body" else "{}"
            elif path == "/schema.json":
                body = json.dumps(document)
            else:
                status, body = 404, "{}"
            raw = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", media)
            self.send_header("Content-Length", str(len(raw)))
            if path == "/api/exports/7":
                self.send_header("X-File", "catalog.csv")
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
        output = tmp_path / "ui"
        _, report = await explore(req, output)
        binding_nodes = [n for n in report["graph"]["nodes"] if n["kind"] == "openapi_link_binding"]
        assert len(binding_nodes) == 1 and binding_nodes[0]["attributes"]["result"]["urls"] == [
            base + "/downloads/files/catalog.csv"
        ]
        assert hits["/api/exports/7"] == hits["/schema.json"] == 1
        before = dict(hits)

        async def forbidden(*args, **kwargs):
            raise AssertionError("Completed checkpoint reopened browser")

        monkeypatch.setattr("magic_scraper.browser_runtime.BrowserRuntime.__aenter__", forbidden)
        summary, replay = await explore(req, output)
        assert summary["metrics"]["requests"] == 0 and dict(hits) == before
        assert [n for n in replay["graph"]["nodes"] if n["kind"] == "openapi_link_binding"] == binding_nodes
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
