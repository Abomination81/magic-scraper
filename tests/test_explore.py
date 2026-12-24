"""Real-browser behavior tests for state discovery and action/network provenance."""

import json
import asyncio
import sys
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from magic_scraper.explore import ExploreRequest, explore
from magic_scraper.harvest import HarvestRequest, harvest
from magic_scraper.models import ApiOperation
from magic_scraper.recipes import compile_operation


PAGES = {
    "/menus": """<button id="menu" aria-expanded="false" aria-controls="choices" onclick="this.setAttribute('aria-expanded','true');document.querySelector('#choices').hidden=false">Menu</button>
      <div id="choices" hidden><a href="/recovered">Recovered directory</a><button id="records" onclick="fetch('/api/'+['menu','rows'].join('-'))">Show records</button></div>
      <details><summary>More resources</summary><a href="/details">Detailed list</a></details>""",
    "/hover": """<style>nav ul ul{display:none}nav li:hover>ul{display:block}</style>
      <nav><ul><li id="hover">Catalog<ul><li><a id="hoverlink" href="/hover-found">Hover-only resource</a></li></ul></li></ul></nav>""",
    "/tabs": """<button role="tab" aria-selected="true" id="one">Overview</button>
      <button role="tab" aria-selected="false" id="two" onclick="this.setAttribute('aria-selected','true');document.querySelector('#one').setAttribute('aria-selected','false');document.querySelector('#tabbody').innerHTML='<a href=/tab-found>Tab resource</a>';fetch('/api/'+['tab','rows'].join('-'))">Records</button><div id="tabbody"></div>""",
    "/selects": """<label for="country">Country</label><select id="country" onchange="const city=document.querySelector('#city');city.innerHTML=this.value==='us'?'<option value=ny>New York</option><option value=sf>San Francisco</option>':'<option value=ldn>London</option><option value=man>Manchester</option>';load()"><option value="us">US</option><option value="uk">UK</option></select>
      <label for="city">City</label><select id="city" onchange="load()"><option value="ny">New York</option><option value="sf">San Francisco</option></select>
      <script>function load(){fetch('/api/selected?country='+document.querySelector('#country').value+'&city='+document.querySelector('#city').value)}</script>""",
    "/scroll": """<div id="scroller" style="height:80px;width:200px;overflow:auto"><div style="height:480px;position:relative"><div id="pool" style="position:absolute;top:0"></div></div></div>
      <script>let scroller=document.querySelector('#scroller');function render(){let start=Math.floor(scroller.scrollTop/40);let pool=document.querySelector('#pool');pool.style.top=(start*40)+'px';pool.innerHTML=Array.from({length:2},(_,i)=>'<div role="row" data-row-key="'+(start+i)+'" style="height:40px">Item '+(start+i)+'</div>').join('');fetch('/api/scroll?start='+start)}scroller.addEventListener('scroll',render);render();</script>""",
    "/framehost": '<iframe id="dataframe" src="/frame" style="width:400px;height:180px"></iframe>',
    "/frame": "<button id=\"framebutton\" onclick=\"fetch('/api/frame-records');this.setAttribute('disabled','')\">Show frame records</button>",
    "/shadow": """<div id="host"></div><script>let root=document.querySelector('#host').attachShadow({mode:'open'});root.innerHTML='<button id="shadowbutton">Show shadow records</button>';root.querySelector('button').onclick=()=>{fetch('/api/shadow-records');root.querySelector('button').disabled=true}</script>""",
    "/forms": """<form role="search" action="/results" method="get"><label for="query">Query</label><input id="query" name="q" required><button type="submit" id="submit">Search</button></form>""",
    "/writes": """<button id="delete" onclick="fetch('/api/delete-record',{method:'POST'})">Delete record</button>
      <button id="load" onclick="fetch('/api/unknown-write',{method:'POST',body:'{}'})">Show records</button>
      <input id="password" type="password" value="DO_NOT_EXPORT_PASSWORD"><input type="hidden" name="token" value="DO_NOT_EXPORT_TOKEN">
      <button id="disabled" disabled>Show unavailable records</button>""",
    "/post-search": """<button id="postsearch" onclick="fetch('/api/search',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({query:'books'})});this.disabled=true">Search records</button>""",
    "/graphql": """<button id="query" onclick="fetch('/graphql',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({query:'query Items { items { id } }'})});this.disabled=true">Show items</button>
      <button id="mutation" onclick="fetch('/graphql',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({query:'mutation Delete { deleteItem(id:1) }'})})">Show mutation test</button>""",
    "/slow": """<script>fetch('/api/slow')</script><button id="fast" onclick="fetch('/api/fast');this.disabled=true">Show fast records</button>""",
    "/many": "".join(f'<button id="b{i}" onclick="this.disabled=true">Show {i}</button>' for i in range(20)),
    "/replay-drift": '<button id="drift" onclick="this.disabled=true">Show changing page</button>',
}


@pytest.fixture
def ui_site():
    hits = Counter()
    posts = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
            posts.append((self.path, body))
            hits["POST " + self.path] += 1
            self.send(200, "application/json", json.dumps({"items": [{"id": 1, "name": "post record"}]}))

        def do_GET(self):
            hits[self.path] += 1
            path = urlsplit(self.path).path
            if path == "/robots.txt":
                return self.send(200, "text/plain", "User-agent: *\nDisallow: /excluded")
            if path == "/api/slow":
                time.sleep(0.5)
            if path.startswith("/api/"):
                rows = [
                    {"id": i, "name": f"fixture {i}"} for i in range(2507 if path == "/api/menu-rows" else 3)
                ]
                return self.send(200, "application/json", json.dumps({"items": rows, "total": len(rows)}))
            body = PAGES.get(path, f"<h1>Resource {path}</h1>")
            if path == "/replay-drift":
                body += f"<p>Revision {hits[self.path]}</p>"
            if path == "/results":
                body = (
                    '<h1>Search results</h1><div role="row" data-row-key="1">'
                    + parse_qs(urlsplit(self.path).query).get("q", [""])[0]
                    + "</div>"
                )
            self.send(
                200,
                "text/html",
                '<!doctype html><html><head><title>UI fixture</title></head><body style="margin:20px">'
                + body
                + "</body></html>",
            )

        def send(self, status, kind, body):
            body = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", hits, posts
    server.shutdown()
    server.server_close()
    thread.join()


def policy(url, **kw):
    settings = dict(
        url=url,
        browser="chromium",
        allow_private=True,
        respect_robots=False,
        delay=0,
        timeout=2,
        settle_ms=50,
        settle_timeout=0.5,
        max_states=10,
        max_actions=50,
        max_action_depth=3,
        max_requests=300,
        max_seconds=30,
        static_discovery=False,
    )
    settings.update(kw)
    return ExploreRequest(**settings)


def controls(report):
    return [c for s in report["ui"]["states"] for f in s["frames"] for c in f["controls"]]


async def test_hidden_menus_details_and_api_to_full_collection(ui_site, tmp_path):
    base, _, _ = ui_site
    result, report = await explore(policy(base + "/menus", max_states=15), tmp_path / "explore")
    assert result["ui_states"] > 2, report["ui"]["deferred"]
    assert any(c["selector"] == "#records" and not c["visible"] for c in controls(report))
    assert any(c["selector"] == "#records" and c["visible"] for c in controls(report))
    assert any("/recovered" in s["url"] for s in report["ui"]["states"])
    operation = next(
        op
        for op in report["api_catalog"]
        if "/api/menu-rows" in op["url"] and op["response_kind"] == "records"
    )
    network = [
        n for n in report["ui"]["network"] if n.get("operation_id") == operation["id"] and n["action_id"]
    ]
    assert network and any(n["phase"] == "exploration" for n in network)
    assert any(e["relation"] == "triggers_request" for e in report["graph"]["edges"])
    recipe = compile_operation(ApiOperation.model_validate(operation))
    acquired = await harvest(
        HarvestRequest(recipe=recipe, allow_private=True, respect_robots=False, delay=0), tmp_path / "harvest"
    )
    assert acquired["records"] == 2507 and acquired["status"] == "complete"
    assert Path(result["artifacts"]["ui-report.json"]).is_file()
    assert len(list((tmp_path / "explore/states").glob("*.json"))) == len(report["ui"]["states"])


@pytest.mark.parametrize("route,expected", [("/hover", "/hover-found"), ("/tabs", "/tab-found")])
async def test_hover_and_tab_paths(ui_site, tmp_path, route, expected):
    base, _, _ = ui_site
    _, report = await explore(policy(base + route, max_states=8), tmp_path)
    assert any(expected in s["url"] for s in report["ui"]["states"]), report["ui"]["deferred"]


async def test_dependent_select_values_explored(ui_site, tmp_path):
    base, hits, _ = ui_site
    _, report = await explore(policy(base + "/selects", max_states=12, max_action_depth=4), tmp_path)
    for combination in ("country=us&city=sf", "country=uk&city=ldn", "country=uk&city=man"):
        assert any(combination in path for path in hits), (combination, report["ui"]["deferred"])
    assert any(
        c["selector"] == "#city" and any(o["value"] == "man" for o in c["options"]) for c in controls(report)
    )


async def test_virtualized_list_uses_real_scroll_container(ui_site, tmp_path):
    base, _, _ = ui_site
    result, report = await explore(policy(base + "/scroll", max_scroll_steps=4, max_action_depth=6), tmp_path)
    items = [
        json.loads(line) for line in Path(result["artifacts"]["dom-items.jsonl"]).read_text().splitlines()
    ]
    assert len({item["record_key"] for item in items}) >= 7
    assert any(d["reason"] == "scroll_step_limit" for d in report["ui"]["deferred"])
    assert report["coverage"]["whole_state_space_complete"] is False


@pytest.mark.parametrize(
    "route,endpoint", [("/framehost", "/api/frame-records"), ("/shadow", "/api/shadow-records")]
)
async def test_frames_and_open_shadow_roots(ui_site, tmp_path, route, endpoint):
    base, hits, _ = ui_site
    _, report = await explore(policy(base + route), tmp_path)
    assert hits[endpoint] > 0, report["ui"]["deferred"]
    assert any(endpoint in op["url"] and op["state"] == "observed" for op in report["api_catalog"])


async def test_supplied_form_values_and_get_submission(ui_site, tmp_path):
    base, hits, _ = ui_site
    _, report = await explore(policy(base + "/forms", form_values={'input[name="q"]': ["books"]}), tmp_path)
    assert hits["/results?q=books"] > 0, report["ui"]["deferred"]
    assert any("q=books" in s["url"] for s in report["ui"]["states"])


async def test_writes_disabled_controls_and_secret_values(ui_site, tmp_path):
    base, _, posts = ui_site
    _, report = await explore(
        policy(base + "/writes", form_values={"#password": ["DO_NOT_EXPORT_INPUT"]}), tmp_path
    )
    assert posts == []
    assert any(n.get("blocked") == "non_read_request_not_enabled" for n in report["ui"]["network"])
    assert any(d["reason"] == "non_acquisition_action" for d in report["ui"]["deferred"])
    assert any(d["reason"] == "disabled_control" for d in report["ui"]["deferred"])
    for p in tmp_path.rglob("*.json"):
        text = p.read_text()
        assert "DO_NOT_EXPORT" not in text


async def test_explicit_read_post_and_graphql_query_capture(ui_site, tmp_path):
    base, _, posts = ui_site
    _, report = await explore(
        policy(base + "/post-search", allowed_read_posts=[base + "/api/search"]), tmp_path / "post"
    )
    assert any(p[0] == "/api/search" for p in posts), report["ui"]["deferred"]
    _, report = await explore(policy(base + "/graphql"), tmp_path / "graphql")
    assert any("query Items" in body for path, body in posts if path == "/graphql")
    assert not any("mutation Delete" in body for path, body in posts if path == "/graphql")
    assert any(n.get("blocked") == "non_read_request_not_enabled" for n in report["ui"]["network"])


async def test_request_cause_is_bound_before_late_response(ui_site, tmp_path):
    base, _, _ = ui_site
    _, report = await explore(policy(base + "/slow", settle_timeout=0.3, max_states=3), tmp_path)
    slow = [n for n in report["ui"]["network"] if "/api/slow" in n["url"] and n.get("operation_id")]
    fast = [n for n in report["ui"]["network"] if "/api/fast" in n["url"] and n.get("operation_id")]
    assert slow and all(n["action_id"] == "" for n in slow)
    assert fast and all(n["action_id"] for n in fast)


async def test_budget_keeps_unvisited_branches(ui_site, tmp_path):
    base, _, _ = ui_site
    _, report = await explore(policy(base + "/many", max_states=2, max_actions=2, max_controls=5), tmp_path)
    assert report["ui"]["state_count"] <= 2 and report["ui"]["actions_executed"] <= 2
    reasons = {d["reason"] for d in report["ui"]["deferred"]}
    assert "unvisited_frontier" in reasons and "control_limit" in reasons


async def test_replay_state_change_is_not_silently_ignored(ui_site, tmp_path):
    base, _, _ = ui_site
    _, report = await explore(policy(base + "/replay-drift"), tmp_path)
    assert any(t.get("reason") == "replay_state_changed" for t in report["ui"]["transitions"])
    assert report["ui"]["actions_executed"] == 0


async def test_bootstrap_actions_define_initial_state(ui_site, tmp_path):
    base, hits, _ = ui_site
    _, report = await explore(
        policy(
            base + "/forms",
            actions=[
                {"kind": "fill", "selector": "#query", "value": "archives"},
                {"kind": "press", "selector": "#query", "value": "Enter"},
            ],
        ),
        tmp_path,
    )
    assert hits["/results?q=archives"] > 0
    assert report["ui"]["states"][0]["url"].endswith("/results?q=archives")
    assert report["ui"]["actions_executed"] == 2


async def test_cli_returns_bounded_exploration_artifacts(ui_site, tmp_path):
    base, _, _ = ui_site
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "magic_scraper",
        "explore",
        base + "/menus",
        "--browser",
        "chromium",
        "--max-states",
        "1",
        "--max-actions",
        "0",
        "--no-static",
        "--allow-private",
        "--ignore-robots",
        "--delay",
        "0",
        "--out",
        str(tmp_path / "output"),
        "--state-dir",
        str(tmp_path / "state"),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(process.communicate(), 15)
    assert process.returncode == 2, stderr.decode()
    result = json.loads(stdout)
    assert result["ui_states"] == 1 and result["ui_actions"] == 0
    assert Path(result["artifacts"]["ui-report.json"]).is_file()
    assert Path(result["artifacts"]["site-map.html"]).is_file()


async def test_option_inventory_and_branch_caps_are_explicit(ui_site, tmp_path):
    base, hits, _ = ui_site
    _, report = await explore(policy(base + "/selects", max_options=1), tmp_path / "options")
    assert any(c.get("omitted_options") for c in controls(report))
    assert not any("country=uk" in path for path in hits)
    _, report = await explore(policy(base + "/many", max_branches=2), tmp_path / "branches")
    assert any(d["reason"] == "opportunity_limit" for d in report["ui"]["deferred"])
