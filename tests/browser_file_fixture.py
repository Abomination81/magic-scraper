"""Owned HTTP pages emitting real downloads, generated blobs and popup exports."""

import base64
import io
import json
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest


@pytest.fixture
def file_site():
    state = dict(
        hits=Counter(),
        rows=10003,
        suffix="",
        delay=0,
        name="records.csv",
        require_cookie=False,
        denied=0,
        native_href="/payload.bin",
        redirect="/payload.bin",
        robots="User-agent: *\nDisallow: /excluded\n",
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            state["hits"][self.path] += 1
            path = urlsplit(self.path).path
            if path == "/archive-api":
                raw = json.dumps([{"id": i, "value": f"archive linked item {i}"} for i in range(3)]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if path == "/robots.txt":
                raw = state["robots"].encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if state[
                "require_cookie"
            ] and "magicfiles=FIXTURE_BROWSER_FILE_COOKIE_35" not in self.headers.get("Cookie", ""):
                state["denied"] += 1
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if path == "/redirect.bin":
                self.send_response(302)
                self.send_header("Location", state["redirect"])
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if path in {"/records.jsonl", "/jsonlines-file"}:
                raw = b"".join(
                    (json.dumps({"id": i, "value": f"row {i}"}) + "\n").encode() for i in range(state["rows"])
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if path in {"/bundle.zip", "/bundle"}:
                from archive_fixture import mixed_archive

                raw = state.get("archive_payload") or mixed_archive(state["rows"])
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Content-Disposition", 'attachment; filename="export.zip"')
                self.end_headers()
                self.wfile.write(raw)
                return
            if path in {"/workbook.xlsx", "/workbook"}:
                from spreadsheet_fixture import package

                raw = package(state["rows"])
                self.send_response(200)
                self.send_header(
                    "Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                )
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Content-Disposition", 'attachment; filename="export.xlsx"')
                self.end_headers()
                self.wfile.write(raw)
                return
            if path == "/payload.bin":
                raw = (
                    "id,value\n" + "".join(f"{i},row {i}\n" for i in range(state["rows"])) + state["suffix"]
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", 'attachment; filename="records.csv"')
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                try:
                    if state["delay"]:
                        self.wfile.write(raw[:1000])
                        self.wfile.flush()
                        time.sleep(state["delay"])
                        self.wfile.write(raw[1000:])
                    else:
                        self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            if path in {
                "/popup",
                "/popup-parquet",
                "/popup-csv",
                "/popup-xlsx",
                "/popup-zip",
                "/popup-jsonlines",
            }:
                body = """<button id=open onclick="window.open('/child','export');this.disabled=true">Open exports</button><script>window.recordCount=ROWS</script>""".replace(
                    "ROWS", str(state["rows"])
                )
                if path == "/popup-parquet":
                    body = body.replace("'/child'", "'/child-parquet'")
                if path == "/popup-csv":
                    body = body.replace("'/child'", "'/child-csv'")
                if path == "/popup-xlsx":
                    body = body.replace("'/child'", "'/child-xlsx'")
                if path == "/popup-zip":
                    body = body.replace("'/child'", "'/child-zip'")
                if path == "/popup-jsonlines":
                    body = body.replace("'/child'", "'/child-jsonlines'")
            elif path == "/frame":
                body = '<iframe src="/blob"></iframe>'
            elif path == "/policy-frame":
                body = '<iframe src="/native-policy"></iframe>'
            elif path == "/http":
                body = '<a download href="/payload.bin" onclick="this.hidden=true">Download data</a>'
            else:
                rows = "window.opener.recordCount" if path in {"/child", "/child-csv"} else str(state["rows"])
                payload = (
                    "'id,value\\n'+Array.from({length:"
                    + rows
                    + "},(_,i)=>`${i},row ${i}\\n`).join('')+"
                    + json.dumps(state["suffix"])
                )
                if path in {
                    "/pdf",
                    "/parquet",
                    "/child-parquet",
                    "/xlsx",
                    "/child-xlsx",
                    "/zip",
                    "/child-zip",
                }:
                    if path == "/pdf":
                        import pymupdf

                        doc = pymupdf.open()
                        page = doc.new_page()
                        page.insert_text(
                            (72, 72), "Generated document evidence preserves exact downloaded source bytes."
                        )
                        data = doc.tobytes()
                        doc.close()
                    elif path in {"/zip", "/child-zip"}:
                        from archive_fixture import mixed_archive

                        data = state.get("archive_payload") or mixed_archive(state["rows"])
                    elif path in {"/xlsx", "/child-xlsx"}:
                        from spreadsheet_fixture import package

                        data = package(state["rows"])
                    else:
                        import pyarrow as pa
                        import pyarrow.parquet as pq

                        buf = io.BytesIO()
                        pq.write_table(
                            pa.table(
                                {
                                    "id": list(range(state["rows"])),
                                    "value": [f"row {i}" for i in range(state["rows"])],
                                }
                            ),
                            buf,
                            row_group_size=113,
                        )
                        data = buf.getvalue()
                    payload = (
                        "Uint8Array.from(atob("
                        + json.dumps(base64.b64encode(data).decode())
                        + "),c=>c.charCodeAt(0))"
                    )
                if path in {"/jsonlines", "/child-jsonlines"}:
                    payload = (
                        "Array.from({length:"
                        + str(state["rows"])
                        + "},(_,i)=>JSON.stringify({id:i,value:`row ${i}`})+'\\n').join('')"
                    )
                name = (
                    "report.jsonl"
                    if path in {"/jsonlines", "/child-jsonlines"}
                    else "report.pdf"
                    if path == "/pdf"
                    else "report.parquet"
                    if path in {"/parquet", "/child-parquet"}
                    else "report.xlsx"
                    if path in {"/xlsx", "/child-xlsx"}
                    else "report.zip"
                    if path in {"/zip", "/child-zip"}
                    else state["name"]
                )
                calls = "save(PAYLOAD,NAME);".replace("PAYLOAD", payload).replace("NAME", json.dumps(name))
                if path == "/native-policy":
                    calls = (
                        "{const a=document.createElement('a');a.href="
                        + json.dumps(state["native_href"])
                        + ";a.download='records.csv';a.click();}"
                    )
                if path == "/two":
                    calls += "save('second payload','records.csv');"
                if path == "/partial":
                    calls += "{const a=document.createElement('a');a.href='/payload.bin';a.download='records.csv';a.click();}"
                if path == "/delayed":
                    calls = "setTimeout(()=>{" + calls + "},300);"
                body = "<button id=download>Download data</button>"
                if path == "/shared":
                    body += "<button id=other>Export same data</button>"
                body += """<script>function save(body,name){let a=document.createElement('a');a.download=name;a.href=URL.createObjectURL(new Blob([body]));a.click()}
                  for(const button of document.querySelectorAll('button'))button.onclick=function(){CALLS this.disabled=true}</script>""".replace(
                    "CALLS", calls
                )
                if path in {"/child-parquet", "/child-csv", "/child-xlsx", "/child-zip", "/child-jsonlines"}:
                    body = body.replace("id=download>", "id=download hidden>")
                    body = body.replace(
                        "function(){",
                        "function(){if(window.opener.recordCount!=="
                        + str(state["rows"])
                        + ")throw Error('opener changed');",
                    )
                    body += """<button id=menu aria-expanded=false onclick="this.setAttribute('aria-expanded','true');document.querySelector('#download').hidden=false;this.disabled=true">Menu</button>"""
            raw = ("<!doctype html><html><body>" + body + "</body></html>").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
