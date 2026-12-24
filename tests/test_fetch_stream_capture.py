"""Real browser fetch bodies, unmodified page consumers, and exact request lineage."""

import gzip
import hashlib
import json
import sqlite3
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs

import pytest

from magic_scraper.explore import explore
from test_event_capture import policy, rows


@pytest.fixture
def fetch_site():
    state = dict(
        method="GET", compression="identity", delay=0, count=4, suffix=b"", unique_links=True, redirect=False
    )
    hits, acks = Counter(), []
    held_response = threading.Event()
    base = ""

    def payload():
        if state.get("line_format"):
            lines = [
                json.dumps(
                    dict(
                        id=i,
                        text="café 🌎 " + str(i),
                        **(
                            {"url": base + "/file-" + str(i if state["unique_links"] else 0) + ".csv"}
                            if not state.get("last_link_only") or i == state["count"] - 1
                            else {}
                        ),
                    ),
                    ensure_ascii=False,
                )
                for i in range(state["count"])
            ]
            data = "\r\n".join(lines).encode()
            return data + (b"\r\n" if state.get("final_newline", True) else b"") + state["suffix"]
        return (
            b"\xef\xbb\xbf"
            + "".join(
                "id: "
                + str(i)
                + "\nevent: record\ndata: "
                + json.dumps(
                    dict(
                        id=i,
                        text="café 🌎 " + str(i),
                        **(
                            {"url": base + "/file-" + str(i if state["unique_links"] else 0) + ".csv"}
                            if not state.get("last_link_only") or i == state["count"] - 1
                            else {}
                        ),
                    ),
                    ensure_ascii=False,
                )
                + "\n\n"
                for i in range(state["count"])
            ).encode()
            + state["suffix"]
        )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def body(self, kind, data, status=200, **headers):
            data = data.encode() if isinstance(data, str) else data
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.do_GET()

        def do_GET(self):
            path = urlsplit(self.path).path
            hits[self.command + " " + path] += 1
            if path == "/robots.txt":
                return self.body("text/plain", "User-agent: *\nAllow: /\n")
            if path == "/ack":
                acks.append(parse_qs(urlsplit(self.path).query))
                return self.body("text/plain", "ok")
            if path.startswith("/file-"):
                return self.body("text/csv", "id,value\n1,verified\n")
            if path == "/redirect":
                return self.body("text/plain", "", 307, Location="/events")
            if path == "/events":
                data = payload()
                if state["compression"] == "gzip":
                    data = gzip.compress(data)
                self.send_response(200)
                self.send_header("Content-Type", state.get("mime", "text/event-stream"))
                self.send_header("Content-Length", str(len(data) + int(state.get("hold_open", False))))
                if state["compression"] != "identity":
                    self.send_header("Content-Encoding", state["compression"])
                self.end_headers()
                try:
                    for at in range(0, len(data), 7 if state["delay"] else len(data)):
                        self.wfile.write(data[at : at + (7 if state["delay"] else len(data))])
                        self.wfile.flush()
                        if state["delay"]:
                            time.sleep(state["delay"])
                    if state.get("hold_open"):
                        held_response.wait(10)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            if path == "/frame":
                return self.body("text/html", '<iframe src="/page"></iframe>')
            if path == "/cross-frame":
                return self.body(
                    "text/html", '<iframe src="' + base.replace("127.0.0.1", "localhost") + '/page"></iframe>'
                )
            if path == "/popup":
                return self.body("text/html", "<button onclick=\"window.open('/page')\">Open report</button>")
            options = dict(method=state["method"])
            if state["method"] == "POST":
                options.update(
                    headers={"Content-Type": "application/json"}, body='{"operation":"read_fixture"}'
                )
            code = """(async () => {
              const r = await fetch(ENDPOINT, OPTIONS), reader=r.body.getReader(), decoder=new TextDecoder();
              let pending='', count=0, last='';
              for (;;) {
                const {done,value}=await reader.read(); if(done)break;
                pending+=decoder.decode(value,{stream:true}); let end;
                while ((end=pending.indexOf('\\n\\n'))>=0) {
                  const block=pending.slice(0,end);pending=pending.slice(end+2);
                  const line=block.split('\\n').find(v=>v.startsWith('data: '));
                  if(line){const item=JSON.parse(line.slice(6));count++;last=item.text;document.querySelector('#last').textContent=last;}
                }
              }
              await fetch('/ack?count='+count+'&last='+encodeURIComponent(last));
            })()""".replace("OPTIONS", json.dumps(options)).replace(
                "ENDPOINT", json.dumps("/redirect" if state["redirect"] else "/events")
            )
            if state.get("line_format"):
                code = (
                    """(async () => {
                  let pending='',count=0,last='';
                  const record = line => {if(!line.trim())return;const item=JSON.parse(line);count++;last=item.text;document.querySelector('#last').textContent=last;};
                  const consume = (text,done=false) => {
                    pending+=text;let end;
                    while((end=pending.indexOf('\\n'))>=0){record(pending.slice(0,end));pending=pending.slice(end+1);}
                    if(done && pending){record(pending);pending='';}
                  };
                  const options=OPTIONS;
                  if(CONSUMER==='xhr'){
                    await new Promise((resolve,reject)=>{
                      const xhr=new XMLHttpRequest();let offset=0;xhr.open(options.method,ENDPOINT);
                      for(const [key,value] of Object.entries(options.headers||{}))xhr.setRequestHeader(key,value);
                      xhr.onprogress=()=>{consume(xhr.responseText.slice(offset));offset=xhr.responseText.length;};
                      xhr.onload=()=>{consume(xhr.responseText.slice(offset),true);resolve();};xhr.onerror=reject;xhr.send(options.body);
                    });
                  }else{
                    const response=await fetch(ENDPOINT,options),reader=response.body.getReader(),decoder=new TextDecoder();
                    for(;;){const {value,done}=await reader.read();if(done){consume(decoder.decode(),true);break;}consume(decoder.decode(value,{stream:true}));}
                  }
                  await fetch('/ack?count='+count+'&last='+encodeURIComponent(last));
                })()""".replace("OPTIONS", json.dumps(options))
                    .replace("ENDPOINT", json.dumps("/redirect" if state["redirect"] else "/events"))
                    .replace("CONSUMER", json.dumps(state.get("consumer", "fetch")))
                )
            return self.body(
                "text/html", '<div id="last" role="row">waiting</div><script>' + code + "</script>"
            )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    base = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield base, state, hits, acks, payload
    held_response.set()
    server.shutdown()
    server.server_close()
    thread.join()


def raw_and_entries(out):
    with sqlite3.connect(out / "events.sqlite3") as db:
        raw = b"".join(v[0] for v in db.execute("SELECT raw FROM stream_chunks ORDER BY n"))
        entries = [json.loads(v[0]) for v in db.execute("SELECT body FROM journal ORDER BY n")]
    return raw, entries


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("compression,delay", [("identity", 0), ("gzip", 0), ("identity", 0.002)])
async def test_fast_and_split_response_bytes_preserve_page_and_replay(
    fetch_site, tmp_path, method, compression, delay
):
    base, state, hits, acks, payload = fetch_site
    state.update(method=method, compression=compression, delay=delay, suffix=b"data: unfinished")
    req = policy(
        base + "/page",
        event_capture={"window_seconds": 0.5, "fetch_streams": {}},
        allowed_read_posts=[base + "/events"],
    )
    result, report = await explore(req, tmp_path)
    saved = rows(tmp_path)
    assert [r["record"]["id"] for r in saved] == list(range(4)), report["ui"]["deferred"]
    assert acks == [{"count": ["4"], "last": ["café 🌎 3"]}]
    assert hits[method + " /events"] == 1
    assert result["events"]["capture_complete"], result["events"]
    raw, entries = raw_and_entries(tmp_path)
    assert raw == payload()
    exported = [v for k, v in result["artifacts"].items() if k.startswith("event_stream_")]
    assert len(exported) == 1
    from pathlib import Path

    assert Path(exported[0]["path"]).read_bytes() == raw
    assert entries[-1]["reason"] == "response_ended"
    assert entries[-1]["unfinished_event"] is True
    assert entries[-1]["response_sha256"] == hashlib.sha256(raw).hexdigest()
    assert entries[0]["method"] == method
    assert all(r["frame_id"] and r["target_id"] and r["network_request_id"] for r in saved)
    assert len([n for n in report["graph"]["nodes"] if "/file-" in n.get("url", "")]) == 4
    before = dict(hits)
    data = (tmp_path / "event-records.jsonl").read_bytes()
    replay, _ = await explore(req, tmp_path)
    assert replay["events"] == result["events"]
    assert dict(hits) == before and (tmp_path / "event-records.jsonl").read_bytes() == data


@pytest.mark.parametrize("path", ["/frame", "/cross-frame", "/popup"])
async def test_frame_and_popup_target_identity(fetch_site, tmp_path, path):
    base, _, _, acks, payload = fetch_site
    req = policy(
        base + path,
        event_capture={"window_seconds": 0.3, "fetch_streams": {}},
        allowed_hosts=[urlsplit(base).netloc, urlsplit(base.replace("127.0.0.1", "localhost")).netloc],
        discover_popups=True,
        max_actions=1 if path == "/popup" else 0,
        max_action_depth=1 if path == "/popup" else 0,
        max_states=4,
    )
    result, report = await explore(req, tmp_path)
    saved = rows(tmp_path)
    assert [r["record"]["id"] for r in saved] == list(range(4)), report["ui"]["deferred"]
    assert len(acks) == 1
    assert raw_and_entries(tmp_path)[0] == payload()
    assert result["events"]["capture_complete"], result["events"]
    if path == "/popup":
        assert all(r["action_id"] for r in saved)


async def test_unapproved_post_still_never_reaches_server(fetch_site, tmp_path):
    base, state, hits, acks, _ = fetch_site
    state["method"] = "POST"
    result, report = await explore(policy(base + "/page", event_capture={"fetch_streams": {}}), tmp_path)
    assert not hits["POST /events"] and not acks
    assert result["events"]["messages"] == 0
    assert any(r["reason"] == "non_read_request_not_enabled" for r in report["ui"]["deferred"])


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_stream_redirect_keeps_final_request_identity(fetch_site, tmp_path, method):
    base, state, hits, acks, payload = fetch_site
    state.update(method=method, redirect=True)
    result, report = await explore(
        policy(
            base + "/page",
            event_capture={"window_seconds": 0.3, "fetch_streams": {}},
            allowed_read_posts=[base + "/redirect", base + "/events"],
        ),
        tmp_path,
    )
    assert [r["record"]["id"] for r in rows(tmp_path)] == list(range(4)), report["ui"]["deferred"]
    assert result["events"]["capture_complete"]
    assert raw_and_entries(tmp_path)[0] == payload()
    assert len(acks) == 1 and hits[method + " /events"] == hits[method + " /redirect"] == 1


@pytest.mark.parametrize(
    "bounds,reason",
    [
        ({"max_bytes": 80, "max_chunk_bytes": 32}, "stream_chunk_byte_budget"),
        ({"line_bytes": 20}, "stream_line_byte_budget"),
        ({"max_pending_bytes": 32}, "stream_pending_byte_budget"),
    ],
)
async def test_stream_limits_are_durable_partial_results(fetch_site, tmp_path, bounds, reason):
    base, _, _, _, payload = fetch_site
    result, _ = await explore(
        policy(base + "/page", event_capture={"window_seconds": 0.3, "fetch_streams": bounds}), tmp_path
    )
    assert reason in result["events"]["issues"]
    assert not result["events"]["capture_complete"]
    raw, _ = raw_and_entries(tmp_path)
    assert payload().startswith(raw)
    if "max_bytes" in bounds:
        assert 0 < len(raw) <= bounds["max_bytes"]


async def test_process_isolated_iframe_stream(fetch_site, tmp_path, monkeypatch):
    from playwright.async_api import BrowserType

    launch = BrowserType.launch

    async def isolated(browser_type, **kw):
        kw["args"] = list(kw.get("args", [])) + ["--site-per-process"]
        return await launch(browser_type, **kw)

    monkeypatch.setattr(BrowserType, "launch", isolated)
    base, _, _, acks, payload = fetch_site
    req = policy(
        base + "/cross-frame",
        event_capture={"window_seconds": 0.3, "fetch_streams": {}},
        allowed_hosts=[urlsplit(base).netloc, urlsplit(base.replace("127.0.0.1", "localhost")).netloc],
    )
    result, report = await explore(req, tmp_path)
    saved = rows(tmp_path)
    assert len(saved) == 4, report["ui"]["deferred"]
    assert result["events"]["capture_complete"]
    assert all(r["target_id"] == r["frame_id"] for r in saved)
    assert raw_and_entries(tmp_path)[0] == payload()
    assert len(acks) == 1


async def test_expired_stream_replay_verifies_raw_exports_without_network(fetch_site, tmp_path, monkeypatch):
    from contextlib import closing
    from pathlib import Path
    from test_operation_sessions import new_profile
    from test_native_replay import expire, no_client

    base, _, hits, _, payload = fetch_site
    with closing(new_profile(tmp_path, base=base)):
        pass
    req = policy(
        base + "/page",
        event_capture={"window_seconds": 0.3, "fetch_streams": {}},
        access_profile="fixture",
        profiles_dir=str(tmp_path / "profiles"),
    )
    out = tmp_path / "job"
    first, _ = await explore(req, out)
    raw = next(v for k, v in first["artifacts"].items() if k.startswith("event_stream_"))
    profile, saved_profile = expire(tmp_path)
    before = dict(hits)
    monkeypatch.setattr("httpx.AsyncClient", no_client)
    replay, _ = await explore(req, out)
    assert replay["events"] == first["events"]
    assert dict(hits) == before and profile.read_bytes() == saved_profile
    assert Path(raw["path"]).read_bytes() == payload()
    Path(raw["path"]).write_bytes(b"altered")
    with pytest.raises(ValueError, match="export changed"):
        await explore(req, out)
    assert dict(hits) == before and profile.read_bytes() == saved_profile
