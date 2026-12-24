"""Actual form/navigation exports, including redirects and ambiguous frames."""

import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

FORM = "/arcgis/rest/services/Fixture/FeatureServer/0/query"


@pytest.fixture
def ordinary_site():
    state = dict(
        hits=Counter(),
        bodies=[],
        status=200,
        headers=[],
        mode="post",
        failures=0,
        payload=b"id,value\n1,ordinary export\n",
        attachment=True,
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            state["bodies"].append(self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode())
            self.do_GET()

        def do_GET(self):
            state["hits"][self.path] += 1
            path = urlsplit(self.path).path
            status, headers, kind = 200, [], "text/html"
            asset = "/asset" if state.get("unrelated_redirect") else "/unrelated"
            if path in {FORM, "/final.csv"}:
                status = state["status"] if state["hits"][self.path] <= state["failures"] else 200
                raw, kind = state["payload"], state.get("content_type", "text/csv")
                if state["attachment"]:
                    headers.append(("Content-Disposition", 'attachment; filename="export.csv"'))
                headers += state["headers"]
                headers += [
                    ("Set-Cookie", "DO_NOT_SAVE_ORDINARY_SECRET=fixture"),
                    ("X-Secret", "ORDINARY_PRIVATE"),
                ]
                if state["mode"] == "redirect" and path == FORM:
                    status, raw, kind, headers = (
                        state.get("redirect_status", 303),
                        b"",
                        "text/html",
                        [("Location", state.get("redirect_location", "/final.csv"))],
                    )
            elif path == "/asset":
                status, raw, headers = 302, b"", [("Location", "/unrelated")]
            elif path == "/unrelated":
                status, raw = 404, b"unrelated missing asset"
            elif path == "/root" and state.get("layout", state["mode"]) == "popup":
                raw = b"<button onclick=\"window.open('/form','records');this.disabled=true\">Open records</button>"
            elif path == "/root" and state.get("layout", state["mode"]) == "frame":
                raw = b'<iframe src="/form"></iframe>'
            elif state["mode"] == "ambiguous":
                raw = (
                    f'<iframe name="one"></iframe><iframe name="two"></iframe>'
                    f'<form id="a" method="post" target="one" action="{FORM}"><input type="hidden" name="where" value="kind=1"></form>'
                    f'<form id="b" method="post" target="two" action="{FORM}"><input type="hidden" name="where" value="kind=2"></form>'
                    '<button onclick="a.submit();b.submit();this.disabled=true">Download exports</button>'
                ).encode()
            else:
                method = "get" if state["mode"] == "get" else "post"
                raw = (
                    f'<form method="{method}" action="{FORM}"><input type="hidden" name="where" value="kind=1">'
                    '<button type="submit">Download export</button></form>'
                    f'<script>fetch("{asset}")</script>'
                ).encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(raw)))
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", state
    server.shutdown()
    server.server_close()
    thread.join()
