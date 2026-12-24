"""Cookie epochs across bootstrap, popup, frame and read-only form exports."""

import html
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from browser_content_fixture import LOGIN

FORM = "/arcgis/rest/services/Fixture/FeatureServer/0/query"


@pytest.fixture
def renewal_site():
    state = dict(
        epoch=0,
        hits=Counter(),
        status=200,
        mode="button",
        prepare_bad=False,
        payload=b"id,value\n1,verified export\n",
        bodies=[],
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            state["bodies"].append(self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode())
            self.do_GET()

        def do_GET(self):
            state["hits"][self.path] += 1
            kind, status, extra = "text/html", 200, {}
            code = (
                "const a=document.createElement('a');a.href='/export.csv';a.download='export.csv';a.click();"
            )
            if state["mode"] == "form_sibling":
                code = (
                    "const f=document.createElement('form');f.method='post';"
                    f"f.action='{FORM}';"
                    "const i=document.createElement('input');i.type='hidden';i.name='where';i.value='kind=1';"
                    "f.appendChild(i);document.body.appendChild(f);f.submit();"
                )
            if self.path == "/start":
                raw = b'<h1 id="ready">Prepared session</h1>'
                if state["prepare_bad"]:
                    raw = b'<div id="ready"></div>' + LOGIN
                extra["Set-Cookie"] = (
                    f"auth=FIXTURE_RENEWAL_EPOCH_{state['epoch']}; Path=/; HttpOnly; SameSite=Lax"
                )
            elif self.path.startswith("/export.csv") or self.path == FORM:
                authorized = f"auth=FIXTURE_RENEWAL_EPOCH_{state['epoch']}" in self.headers.get("Cookie", "")
                raw = state["payload"] if authorized else LOGIN
                kind = "text/csv" if authorized else "text/html"
                status = 200 if authorized else state["status"]
                extra["Content-Disposition"] = 'attachment; filename="export.csv"'
            elif self.path == "/other.csv":
                raw, kind = b"<html><h1>Ordinary HTML report</h1></html>", "text/html"
                extra["Content-Disposition"] = 'attachment; filename="other.csv"'
            elif self.path == "/missing.csv":
                raw, status = b"Missing export", 404
                extra["Content-Disposition"] = 'attachment; filename="missing.csv"'
            elif self.path == "/auto":
                raw = (
                    "<script>window.addEventListener('load',()=>{" + code + "})</script><h1>Export</h1>"
                ).encode()
            elif self.path == "/popup":
                raw = b"<button onclick=\"window.open('/menu','records');this.disabled=true\">Open records</button>"
            elif self.path == "/frame":
                raw = b'<iframe src="/menu"></iframe>'
            elif self.path == "/post":
                raw = (
                    f'<form method="post" action="{FORM}"><input type="hidden" name="where" value="kind=1"><button type="submit">Download export</button></form>'
                ).encode()
            else:
                if state["mode"] == "double":
                    code += "a.click();"
                if state["mode"] in {"sibling", "form_sibling"}:
                    code = (
                        "const sibling=document.createElement('a');sibling.href=window.URL.createObjectURL(new Blob(['kind,value\\nsibling,retained\\n']));sibling.download='sibling.csv';sibling.click();"
                        + code
                    )
                if state["mode"] == "mixed":
                    code += "const b=document.createElement('a');b.href='/other.csv';b.download='other.csv';b.click();"
                button = (
                    '<button id="export" onclick="'
                    + html.escape(code + "this.disabled=true", quote=True)
                    + '">Download export</button>'
                )
                if self.path == "/menu":
                    button = (
                        '<button id="menu" aria-expanded="false" onclick="this.setAttribute(\'aria-expanded\',\'true\');document.querySelector(\'#choices\').hidden=false">More resources</button><div id="choices" hidden>'
                        + button
                        + "</div>"
                    )
                if state["mode"] == "unrelated":
                    button += '<a href="/missing.csv" download="missing.csv">Download unrelated</a>'
                raw = button.encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(raw)))
            for k, v in extra.items():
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
