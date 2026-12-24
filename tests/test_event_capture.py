import base64
import hashlib
import json
import struct
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from magic_scraper.explore import ExploreRequest, explore
from magic_scraper.event_spec import EventCaptureOptions, socket_urls
from magic_scraper.event_store import EventStore, EventLimit

READ = '{"op":"watch","feed":"prices"}'


@pytest.fixture
def event_site():
    hits, sent = Counter(), []
    base = outside = ""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def body(self, kind, body, status=200, **headers):
            body = body.encode() if isinstance(body, str) else body
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def frame(self, data, opcode=1):
            data = data.encode() if isinstance(data, str) else data
            header = (
                bytes([0x80 | opcode, len(data)])
                if len(data) < 126
                else bytes([0x80 | opcode, 126]) + struct.pack("!H", len(data))
            )
            self.wfile.write(header + data)
            self.wfile.flush()

        def do_GET(self):
            group = "main" if self.server.server_port == urlsplit(base).port else "outside"
            path = urlsplit(self.path).path
            query = parse_qs(urlsplit(self.path).query)
            hits[group + " " + path] += 1
            if path == "/robots.txt":
                return self.body("text/plain", "User-agent: *\nDisallow: /denied")
            if path == "/repeat":
                sent.append(("last_event_id", self.headers.get("Last-Event-ID")))
                data = (
                    'retry: 10\nid: repeated\nevent: record\ndata: {"part":\ndata: "α"}\n\n'
                    'id: repeated\nevent: record\ndata: {"part":"β"}\n\n'
                    'id:\nevent: record\ndata: {"part":"γ"}\n\n'
                    'id: resume\nevent: record\ndata: {"part":"δ"}\n\n'
                    if hits[group + " /repeat"] == 1
                    else 'event: record\ndata: {"part":"ε"}\n\nevent: done\ndata: {}\n\n'
                )
                return self.body("text/event-stream", data)
            if path == "/reconnect":
                return self.body(
                    "text/html",
                    "<script>const s=new EventSource('/repeat');s.addEventListener('done',()=>s.close())</script>",
                )
            if path == "/many-feeds":
                return self.body(
                    "text/html", "<script>for(let i=0;i<5;i++)new EventSource('/hold?n='+i)</script>"
                )
            if path == "/hold":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    self.wfile.write(b'data: {"part":1}\n\n')
                    self.wfile.flush()
                    threading.Event().wait(1)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            if path == "/pristine-worker":
                script = "new WebSocket('" + outside.replace("http:", "ws:") + "/ws')"
                code = (
                    "const f=document.createElement('iframe');document.body.append(f);new f.contentWindow.SharedWorker(URL.createObjectURL(new Blob(["
                    + json.dumps(script)
                    + "],{type:'text/javascript'})))"
                )
                return self.body("text/html", "<body><script>" + code + "</script></body>")
            if path in ["/ws", "/read", "/write", "/denied"]:
                key = self.headers.get("Sec-WebSocket-Key", "")
                if not key:
                    return self.body("text/plain", "not a websocket", 400)
                self.send_response(101)
                self.send_header("Upgrade", "websocket")
                self.send_header("Connection", "Upgrade")
                self.send_header(
                    "Sec-WebSocket-Accept",
                    base64.b64encode(
                        hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
                    ).decode(),
                )
                if self.headers.get("Sec-WebSocket-Protocol"):
                    self.send_header("Sec-WebSocket-Protocol", self.headers["Sec-WebSocket-Protocol"])
                self.end_headers()
                self.connection.settimeout(1)
                try:
                    if path in ["/read", "/write"]:
                        head = self.rfile.read(2)
                        if not head:
                            return
                        length = head[1] & 127
                        if length == 126:
                            length = struct.unpack("!H", self.rfile.read(2))[0]
                        mask = self.rfile.read(4) if head[1] & 128 else b""
                        data = self.rfile.read(length)
                        if mask:
                            data = bytes(v ^ mask[i % 4] for i, v in enumerate(data))
                        if head[0] & 15 in (1, 2):
                            sent.append(data)
                        else:
                            return
                    self.frame(
                        json.dumps(
                            {"id": 1, "url": base + "/file.csv", "precise": 123456789012345678901234567890}
                        )
                    )
                    self.frame(json.dumps({"id": 1, "value": "duplicate occurrence"}))
                    self.frame(b"\x00\xff\x01", 2)
                    self.frame(b"\x03\xe8", 8)
                except (BrokenPipeError, ConnectionResetError, TimeoutError):
                    pass
                return
            if path == "/redirect":
                return self.body("text/plain", "", 302, Location=outside.replace("http:", "ws:") + "/ws")
            if path == "/feed":
                count = int(query.get("count", ["3"])[0])
                parts = []
                for i in range(count):
                    row = json.dumps(
                        {"id": i, "name": f"café {i}", **({"url": base + "/file.csv"} if i == 0 else {})},
                        ensure_ascii=False,
                    )
                    parts.append(
                        "id: " + ("" if i == 1 else str(i)) + "\nevent: record\ndata: " + row + "\n\n"
                    )
                parts.append("event: done\ndata: {}\n\n")
                return self.body("text/event-stream", "".join(parts))
            if path == "/file.csv":
                return self.body("text/csv", "id,value\n1,acquired\n")
            if path == "/fetch":
                return self.body("text/html", "<script>fetch('/feed').then(r=>r.text())</script>")
            if path == "/frame":
                return self.body("text/html", '<iframe src="/push?mode=sse"></iframe>')
            if path == "/cross-frame":
                return self.body(
                    "text/html",
                    '<iframe src="' + base.replace("127.0.0.1", "localhost") + '/push?mode=sse"></iframe>',
                )
            if path == "/two-popups":
                return self.body(
                    "text/html",
                    '<button id="a" onclick="window.open(\'/push?mode=sse\')">Show live records A</button><button id="b" onclick="window.open(\'/push?mode=ws\')">Show live records B</button>',
                )
            if path == "/frame-worker":
                return self.body("text/html", '<iframe src="/worker"></iframe>')
            if path == "/popup-worker":
                return self.body(
                    "text/html", "<button onclick=\"window.open('/worker')\">Show worker records</button>"
                )
            if path == "/popup":
                return self.body(
                    "text/html",
                    '<button id="open" onclick="window.open(\'/push?mode=sse\')">Show live records</button>',
                )
            if path == "/large-popup":
                return self.body(
                    "text/html",
                    '<button id="open" onclick="window.open(\'/push?mode=sse&count=10003\')">Show live records</button>',
                )
            if path == "/worker":
                script = (
                    ("new SharedWorker(" if query.get("shared") else "new Worker(")
                    + "URL.createObjectURL(new Blob(["
                    + json.dumps("new WebSocket('" + outside.replace("http:", "ws:") + "/ws')")
                    + "],{type:'text/javascript'})))"
                )
                return self.body("text/html", "<script>" + script + "</script>")
            mode = query.get("mode", ["both"])[0]
            code = ""
            if mode in ["both", "sse"]:
                code += (
                    "const s=new EventSource('/feed?count="
                    + query.get("count", ["3"])[0]
                    + "');s.addEventListener('record',e=>document.querySelector('#last').textContent=JSON.parse(e.data).name);s.addEventListener('done',()=>s.close());"
                )
            if mode != "sse":
                endpoint = query.get("endpoint", ["/ws"])[0]
                host = outside if query.get("outside") else base
                protocols = ",['read.v1']" if endpoint == "/read" else ""
                code += (
                    "const w=new WebSocket("
                    + json.dumps(host.replace("http:", "ws:") + endpoint)
                    + protocols
                    + ");"
                )
                if endpoint in ["/read", "/write"]:
                    value = json.dumps(READ if endpoint == "/read" else "DELETE")
                    if query.get("binary"):
                        value = "new TextEncoder().encode(" + value + ")"
                    code += "w.onopen=()=>w.send(" + value + ");"
            return self.body(
                "text/html",
                "<!doctype html><title>Live records</title><div id=last role=row>Waiting</div><script>"
                + code
                + "</script>",
            )

    servers = [ThreadingHTTPServer(("127.0.0.1", 0), Handler) for _ in range(2)]
    base, outside = [f"http://127.0.0.1:{s.server_port}" for s in servers]
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in servers]
    for t in threads:
        t.start()
    yield base, outside, hits, sent
    for s in servers:
        s.shutdown()
        s.server_close()
    for t in threads:
        t.join()


def policy(url, **kw):
    values = dict(
        url=url,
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
        event_capture={"window_seconds": 0.2},
    )
    values.update(kw)
    return ExploreRequest(**values)


def rows(out):
    return [json.loads(x) for x in (out / "event-records.jsonl").read_text().splitlines()]


async def test_exact_sse_socket_binary_numbers_links_and_offline_replay(event_site, tmp_path):
    base, _, hits, _ = event_site
    req = policy(base + "/push")
    result, report = await explore(req, tmp_path)
    assert result["events"]["messages"] == 7, report["ui"]["deferred"]
    saved = rows(tmp_path)
    assert [r["record"]["id"] for r in saved if r["protocol"] == "sse" and r["event_name"] == "record"] == [
        0,
        1,
        2,
    ]
    assert [r["event_id"] for r in saved if r["protocol"] == "sse" and r["event_name"] == "record"] == [
        "0",
        "",
        "2",
    ]
    ws = [r for r in saved if r["protocol"] == "websocket"]
    assert len(ws) == 3 and ws[0]["record"]["precise"] == {"$number": "123456789012345678901234567890"}
    assert base64.b64decode(ws[2]["data"]) == b"\x00\xff\x01"
    assert any(n["url"] == base + "/file.csv" for n in report["graph"]["nodes"])
    assert (
        result["events"]["capture_complete"] and result["events"]["remote_completeness"] == "not_established"
    )
    before = dict(hits)
    payload = (tmp_path / "event-records.jsonl").read_bytes()
    again, _ = await explore(req, tmp_path)
    assert dict(hits) == before and (tmp_path / "event-records.jsonl").read_bytes() == payload
    assert again["events"] == result["events"]


@pytest.mark.parametrize("capture", [True, False])
@pytest.mark.parametrize("endpoint", ["/ws", "/redirect"])
async def test_socket_outside_scope_and_redirect_denied(event_site, tmp_path, capture, endpoint):
    base, _, hits, _ = event_site
    query = "?mode=ws&endpoint=" + endpoint + ("&outside=1" if endpoint == "/ws" else "")
    await explore(
        policy(base + "/push" + query, event_capture={"window_seconds": 0.2} if capture else None), tmp_path
    )
    assert hits["outside /ws"] == 0


async def test_worker_cannot_open_ungoverned_socket(event_site, tmp_path):
    base, _, hits, _ = event_site
    result, report = await explore(policy(base + "/worker"), tmp_path)
    assert hits["main /worker"] == 1
    assert any(d["reason"] == "worker_network_not_governed" for d in report["ui"]["deferred"])
    assert hits["outside /ws"] == 0


@pytest.mark.parametrize("path", ["/worker?shared=1", "/frame-worker", "/popup-worker"])
@pytest.mark.parametrize("capture", [False, True])
async def test_worker_scope_in_child_targets(event_site, tmp_path, path, capture):
    base, _, hits, _ = event_site
    _, report = await explore(
        policy(
            base + path,
            max_actions=10,
            max_action_depth=1,
            max_states=5,
            discover_popups=True,
            event_capture={"window_seconds": 0.2} if capture else None,
        ),
        tmp_path,
    )
    assert hits["main /worker"] >= 1
    assert hits["outside /ws"] == 0
    if capture:
        assert any(d["reason"] == "worker_network_not_governed" for d in report["ui"]["deferred"])


@pytest.mark.parametrize("declared,binary", [(False, False), (True, False), (True, True)])
async def test_outgoing_exact_read_contract_and_encoding(event_site, tmp_path, declared, binary):
    base, _, hits, sent = event_site
    options = {"window_seconds": 0.3}
    if declared:
        options["socket_reads"] = [
            dict(
                url=base.replace("http:", "ws:") + "/read",
                read_only=True,
                protocol_sha256=[hashlib.sha256(b"read.v1").hexdigest()],
                message_sha256=[hashlib.sha256(READ.encode()).hexdigest()],
            )
        ]
    result, _ = await explore(
        policy(
            base + "/push?mode=ws&endpoint=/read" + ("&binary=1" if binary else ""), event_capture=options
        ),
        tmp_path,
    )
    assert sent == ([READ.encode()] if declared and not binary else [])
    assert result["events"]["messages"] == (3 if declared and not binary else 0)
    assert hits["main /read"] == int(declared)
    assert READ not in (tmp_path / "event-records.jsonl").read_text()


async def test_unknown_outgoing_write_never_reaches_server(event_site, tmp_path):
    base, _, _, sent = event_site
    await explore(policy(base + "/push?mode=ws&endpoint=/write"), tmp_path)
    assert not sent


async def test_socket_robots_policy(event_site, tmp_path):
    base, _, hits, _ = event_site
    await explore(policy(base + "/push?mode=ws&endpoint=/denied", respect_robots=True), tmp_path)
    assert hits["main /robots.txt"] >= 1 and hits["main /denied"] == 0


@pytest.mark.parametrize("path", ["/frame", "/popup"])
async def test_child_target_stream_capture(event_site, tmp_path, path):
    base, _, _, _ = event_site
    result, report = await explore(
        policy(base + path, max_actions=10, max_action_depth=1, max_states=5, discover_popups=True), tmp_path
    )
    assert any(r["protocol"] == "sse" and r.get("record", {}).get("id") == 0 for r in rows(tmp_path)), report[
        "ui"
    ]["deferred"]
    assert result["events"]["capture_complete"]


async def test_fetch_stream_is_explicitly_unavailable(event_site, tmp_path):
    base, _, _, _ = event_site
    result, _ = await explore(policy(base + "/fetch"), tmp_path)
    assert "streaming_fetch_body_not_captured" in result["events"]["issues"]
    assert not result["events"]["capture_complete"]


async def test_event_budget_preserves_prefix(event_site, tmp_path):
    base, _, _, _ = event_site
    result, _ = await explore(
        policy(base + "/push?mode=sse&count=100", event_capture={"window_seconds": 0.2, "max_messages": 3}),
        tmp_path,
    )
    assert result["events"]["messages"] == 3 and not result["events"]["capture_complete"]
    assert [r["record"]["id"] for r in rows(tmp_path)] == [0, 1, 2]


@pytest.mark.parametrize("damage", ["export", "journal", "missing", "identity"])
async def test_event_replay_rejects_corrupt_saved_evidence(event_site, tmp_path, damage):
    base, _, hits, _ = event_site
    req = policy(base + "/push?mode=sse")
    await explore(req, tmp_path)
    before = dict(hits)
    if damage == "export":
        (tmp_path / "event-records.jsonl").write_text("{}\n")
    elif damage == "missing":
        (tmp_path / "events.sqlite3").unlink()
    elif damage == "identity":
        req = req.model_copy(update={"event_capture": EventCaptureOptions(window_seconds=2)})
    else:
        import sqlite3

        with sqlite3.connect(tmp_path / "events.sqlite3") as db:
            db.execute("UPDATE journal SET body='{}' WHERE n=2")
    with pytest.raises(ValueError):
        await explore(req, tmp_path)
    assert dict(hits) == before


@pytest.mark.parametrize(
    "url",
    [
        "wss://user:pass@example.com/ws",
        "wss://example.com/ws#x",
        "ws://example.com/\nws",
        "http://example.com/ws",
    ],
)
def test_socket_url_contract_rejects_invalid_input(url):
    with pytest.raises(ValueError):
        socket_urls(url)


def test_event_store_atomic_limit_and_precise_parse(tmp_path):
    store = EventStore(tmp_path, EventCaptureOptions(max_messages=1), {"id": "fixture"})
    try:
        store.append(dict(kind="open", connection="a", protocol="sse", url="https://example.com/events"))
        row = store.append(
            dict(
                kind="message",
                connection="a",
                protocol="sse",
                url="https://example.com/events",
                payload='{"n":-0,"literal":{"$number":"1"}}',
            )
        )
        assert row["record"] == {"n": {"$number": "-0"}, "literal": {"$object": [["$number", "1"]]}}
        anchor = store.anchor()
        with pytest.raises(EventLimit):
            store.append(dict(kind="message", connection="a", payload="{}"))
        assert store.anchor()["entries"] == anchor["entries"]
        store.validate()
    finally:
        store.close()
