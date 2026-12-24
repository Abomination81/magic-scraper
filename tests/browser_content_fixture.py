"""Cookie expiry with an HTML attachment and an independent valid sibling export."""

import json
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import pytest

LOGIN = b"<html><title>Sign in</title><form><input type=password></form></html>"


@pytest.fixture
def content_auth_site():
    state = dict(epoch=0, hits=Counter(), authorized=[], rows=10003)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            state["hits"][self.path] += 1
            kind = "text/html"
            extra = {}
            if self.path == "/start":
                raw = b"<html><title>Read session</title><div id=ready>Ready</div></html>"
                extra["Set-Cookie"] = (
                    f"auth=FIXTURE_CONTENT_EPOCH_{state['epoch']}; Path=/; HttpOnly; SameSite=Lax"
                )
            elif self.path == "/export.csv":
                authorized = f"auth=FIXTURE_CONTENT_EPOCH_{state['epoch']}" in self.headers.get("Cookie", "")
                state["authorized"].append(authorized)
                raw = (
                    ("id,value\n" + "".join(f"{i},row {i}\n" for i in range(state["rows"]))).encode()
                    if authorized
                    else LOGIN
                )
                kind = "text/csv" if authorized else "text/html"
                extra["Content-Disposition"] = 'attachment; filename="export.csv"'
            else:
                sibling = json.dumps("kind,value\nsibling,retained\n")
                code = f"const a=document.createElement('a');a.href=window.URL.createObjectURL(new Blob([{sibling}]));a.download='sibling.csv';a.click();const b=document.createElement('a');b.href='/export.csv';b.download='export.csv';b.click();this.disabled=true;"
                raw = (
                    '<html><title>Exports</title><button id="download" onclick="'
                    + code.replace("&", "&amp;").replace('"', "&quot;")
                    + '">Download exports</button></html>'
                ).encode()
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(raw)))
            for key, value in extra.items():
                self.send_header(key, value)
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
