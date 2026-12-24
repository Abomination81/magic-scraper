"""Local published UI whose real popup reveals a capped GraphQL reader."""

import json
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from test_captures import QUERY, data


@pytest.fixture
def popup_api_site():
    state = {"hits": Counter(), "total": 2507, "cap": 113, "revision": "stable", "bodies": []}
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, kind, value):
            raw = (json.dumps(value) if kind == "application/json" else value).encode()
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self):
            state["hits"]["POST " + self.path] += 1
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            state["bodies"].append(json.loads(json.dumps(body)))
            body["variables"]["first"] = min(body["variables"]["first"], state["cap"])
            self.send("application/json", data(body, total=state["total"]))

        def do_GET(self):
            state["hits"][self.path] += 1
            path = urlsplit(self.path).path
            if path == "/api/delayed":
                release.wait(3)
                return self.send("application/json", {"items": [{"id": "slow"}]})
            if path == "/api/fast":
                release.set()
                return self.send("application/json", {"items": [{"id": "fast"}]})
            if path == "/":
                html = """<script>window.datasetRegion='north'</script><button id=open onclick="window.open('/popup','catalog');this.disabled=true">Open results</button>"""
            elif path == "/popup":
                payload = json.dumps(
                    {"query": QUERY, "variables": {"region": "north", "first": 500, "after": None}}
                )
                html = (
                    """<button id=menu aria-expanded=false onclick="this.setAttribute('aria-expanded','true');document.querySelector('#load').hidden=false">Menu</button><button id=load hidden>Show data</button><div id=rows></div><script>
                  document.querySelector('#load').onclick=async function(){
                    if(window.opener.datasetRegion!=='north')throw Error('opener missing');
                    const response=await fetch('/'+['graph','ql'].join(''),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(PAYLOAD)});
                    const value=await response.json();document.querySelector('#rows').innerHTML=value.data.items.edges.slice(0,3).map(x=>'<div role="row" data-row-key="'+x.node.id+'">'+x.node.id+'</div>').join('');this.disabled=true;
                  }</script>""".replace("PAYLOAD", payload)
                    + f"<p>{state['revision']}</p>"
                )
            elif path == "/late":
                html = """<button id=open onclick="window.open('/late-child','late');this.disabled=true">Open delayed records</button>"""
            elif path == "/late-child":
                html = """<script>fetch('/api/delayed')</script><button id=fast onclick="fetch('/api/fast');this.disabled=true">Show fast records</button>"""
            elif path == "/delayed-navigation":
                html = """<button id=open onclick="let p=window.open('','delayed');setTimeout(()=>p.location='/leaf',300);this.disabled=true">Open delayed page</button>"""
            elif path == "/close-opener":
                html = """<button id=open onclick="window.open('/middle','middle');this.disabled=true">Open middle</button>"""
            elif path == "/middle":
                html = """<button id=open onclick="window.open('/closer','closer');this.disabled=true">Open child</button>"""
            elif path == "/closer":
                html = """<button id=close onclick="window.opener.close();this.disabled=true">Show without opener</button><button id=fast onclick="fetch('/api/fast');this.disabled=true">Show records</button>"""
            elif path == "/frame-popup":
                html = """<button id=open onclick="window.open('/framed','frame-window');this.disabled=true">Open framed records</button>"""
            elif path == "/named-reuse":
                html = """<button id=open onclick="window.open('/leaf','named');this.disabled=true;document.querySelector('#second').hidden=false">Open first</button><button id=second hidden onclick="window.open('/leaf?second','named');this.disabled=true">Open second</button>"""
            elif path == "/written":
                html = """<button id=open>Open generated page</button><script>
                    document.querySelector('#open').onclick=function(){
                    const p=window.open('','written');p.document.write(PAYLOAD);p.document.close();this.disabled=true;
                    }</script>""".replace(
                    "PAYLOAD",
                    json.dumps(
                        state.get(
                            "generated_payload",
                            "<button id=fast onclick=\"fetch('/api/fast');this.disabled=true\">Show records</button>",
                        )
                    ),
                )
            elif path == "/generated-host":
                html = """<button id=open onclick="window.open('/written','writer');this.disabled=true">Open writer</button>"""
            elif path == "/framed":
                html = "<iframe id=reader src=/leaf></iframe>"
            else:
                html = """<button id=fast onclick="fetch('/api/fast');this.disabled=true">Show records</button>"""
            self.send(
                "text/html",
                "<!doctype html><html><title>Popup source</title><body>" + html + "</body></html>",
            )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join()
