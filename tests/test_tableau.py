"""Real browser/HTTP tests for Tableau's bounded SDK reader contract."""

import asyncio
import json
import math
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from magic_scraper.harvest import HarvestRequest, harvest
from magic_scraper.recipes import CollectionRecipe, compile_operation
from magic_scraper.models import ApiOperation, DiscoveryRequest
from magic_scraper.discovery import discover
from magic_scraper.tableau_inspect import TableauInspectRequest, inspect_tableau
from magic_scraper.tableau_spec import TableauFilter

SDK = r"""
const prefix='/vizql/w/Fixture/v/View/sessions/fixture-session/commands/tabdoc/';
const query={parameters:{Region:'all'},filters:{}};
async function call(name,args={}) {
 const r=await fetch(prefix+name,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(args)});
 const data=await r.json();if(!r.ok)throw {errorCode:data.code||'server_error',message:data.message||String(r.status)};return data;
}
class Value {constructor(v){this.raw=v;}get nativeValue(){return this.raw}get value(){return this.raw??'%null%'}
 get formattedValue(){return this.raw===null?'Null':String(this.raw)}get aliasValue(){return null}get hasAlias(){return false}}
class ParameterValue extends Value {get aliasValue(){return this.raw==='north'?'Northern region':null}
 get hasAlias(){return this.raw==='north'}}
const columns=[{fieldName:'Name',fieldId:'name',dataType:'string',index:0},
 {fieldName:'Category',fieldId:'category',dataType:'string',index:1},
 {fieldName:'Amount',fieldId:'amount',dataType:'float',index:2},
 {fieldName:'Nullable',fieldId:'nullable',dataType:'string',index:3}];
class Reader {
 constructor(d){this.id=d.id;this.totalRowCount=d.total;this.pageCount=d.pages}
 async getPageAsync(page){const d=await call('get-data-table-reader-page',{id:this.id,page});
  return {columns:d.duplicateColumns?[columns[0],columns[0],...columns.slice(2)]:columns,
   data:d.rows.map(row=>row.map(v=>new Value(v))),isTotalRowCountLimited:d.limited,totalRowCount:d.rows.length,isSummaryData:d.summary};}
 async releaseAsync(){await call('release-data-table-reader',{id:this.id})}
}
async function reader(mode,size){return new Reader(await call('create-'+mode+'-data-table-reader',{mode,size,query}))}
const tables=[{id:'table-1',caption:'Fixture records'}];
const ds={id:'source-1',name:'Fixture source',isPrimary:true,
 getLogicalTablesAsync:async()=>tables,getLogicalTableDataReaderAsync:async(id,size)=>reader('logical',size)};
const sheet={name:'Rows',sheetType:'worksheet',
 getSummaryColumnsInfoAsync:async()=>columns,
 getSummaryDataReaderAsync:async(size)=>reader('summary',size),
 getUnderlyingTableDataReaderAsync:async(id,size)=>reader('underlying',size),
 getUnderlyingTablesAsync:async()=>call('api-get-worksheet-logical-table-ids'),
 getDataSourcesAsync:async()=>[ds],
 applyFilterAsync:async(field,values,type)=>{const r=await call('categorical-filter',{field,values,type});
  if(type==='all')delete query.filters[field];else query.filters[field]=values;
  if(r.resetRegion)query.parameters.Region=r.resetRegion;},
 getFiltersAsync:async()=>[{fieldName:'Category',filterType:'categorical',isAllSelected:!query.filters.Category,
  isExcludeMode:false,appliedValues:(query.filters.Category||[]).map(v=>new Value(v)),
  getDomainAsync:async(type)=>({values:(await call('api-get-categorical-filter-domain',{field:'Category',type,query})).map(v=>new Value(v))})}]
};
export const TableauEventType={FirstInteractive:'firstinteractive',VizLoadError:'vizloaderror'};
export const FilterUpdateType={Replace:'replace',All:'all'};
export const FilterDomainType={Relevant:'relevant',Database:'database'};
export class TableauViz extends HTMLElement {
 constructor(){super();this.workbook={name:'Fixture workbook',activeSheet:{name:'Dashboard',sheetType:'dashboard',worksheets:[sheet]},
 publishedSheetsInfo:[{name:'Dashboard',sheetType:'dashboard',index:0}],
 activateSheetAsync:async(name)=>{await call('activate-sheet',{name});},
 getParametersAsync:async()=>[{name:'Region',dataType:'string',currentValue:new Value(query.parameters.Region),
   allowableValues:{type:'list',allowableValues:['all','north'].map(v=>new ParameterValue(v))},
   changeValueAsync:async(value)=>{const r=await call('set-parameter-value',{name:'Region',value});
     query.parameters.Region=r.value??(value==='Northern region'?'north':value);}}],
 changeParameterValueAsync:async(name,value)=>{await call('set-parameter-value',{name,value});query.parameters[name]=value;}};}
 async connectedCallback(){
  const r=await fetch('/vizql/w/Fixture/v/View/bootstrapSession/sessions/fixture-session',{method:'POST'});
  if(r.ok)this.dispatchEvent(new Event('firstinteractive'));else this.dispatchEvent(new CustomEvent('vizloaderror',{detail:{errorCode:'permission_denied'}}));
 }
}
customElements.define('tableau-fixture-viz',TableauViz);
"""


@pytest.fixture
def tableau_site():
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.execute(
        "CREATE TABLE data(ordinal INTEGER PRIMARY KEY,name TEXT,category TEXT,amount REAL,nullable TEXT)"
    )
    db.executemany(
        "INSERT INTO data VALUES (?,?,?,?,?)",
        [(i, f"Name {i:05}", "even" if i % 2 == 0 else "odd", i / 10, None) for i in range(2507)],
    )
    db.commit()
    state = {
        "db": db,
        "cap": 37,
        "mode": "normal",
        "calls": [],
        "readers": {},
        "next_reader": 0,
        "deny_underlying": False,
        "auth": False,
        "slow": False,
        "releases": 0,
    }
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send(self, code, data, content_type="application/json", headers=None):
            raw = (json.dumps(data) if content_type == "application/json" else data).encode()
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            path = urlsplit(self.path).path
            state.setdefault("http_calls", []).append(("GET", path))
            if state.get("native_auth"):
                state.setdefault("native_calls", []).append(("GET", path, dict(self.headers)))
            if path == "/robots.txt":
                return self.send(200, "User-agent: *\nDisallow:\n", "text/plain")
            if path == "/catalog":
                return self.send(
                    200, state.get("catalog", '<a href="/views/Fixture/View">Dataset</a>'), "text/html"
                )
            if path == "/javascripts/api/tableau.embedding.3.latest.min.js":
                sdk = state.get("sdk", SDK)
                if state.get("native_auth"):
                    state["sdk_count"] = state.get("sdk_count", 0) + 1
                    sdk = sdk.replace("fixture-session", "private-runtime-" + str(state["sdk_count"]) + ":0")
                    if state.get("native_start"):
                        sdk = sdk.replace(
                            "async connectedCallback(){",
                            "async connectedCallback(){"
                            "await fetch('/vizql/w/Fixture/v/View/startSession/sessions/prior-runtime:0/viewing?:embed=y',"
                            "{method:'POST'});",
                        )
                return self.send(200, sdk, "text/javascript")
            if path == "/prepare":
                if state.get("native_auth"):
                    token = state["native_token"]
                    script = (
                        "fetch('/views/Fixture/View',{headers:{Authorization:"
                        + json.dumps(token)
                        + "}}).then(()=>{document.body.innerHTML='<h1 id=ready>Ready</h1>'})"
                    )
                    headers = {}
                    if state["native_auth"] == "cookie":
                        headers = {"Set-Cookie": "tableau_native=" + token + "; Path=/; HttpOnly"}
                        script = "document.body.innerHTML='<h1 id=ready>Ready</h1>'"
                    return self.send(200, "<body><script>" + script + "</script>", "text/html", headers)
                return self.send(
                    200,
                    '<h1 id="ready">Ready</h1>',
                    "text/html",
                    {"Set-Cookie": "tableau_fixture_auth=private; Path=/"},
                )
            if path == "/views/Fixture/View":
                if state.get("native_auth") and not self.native_authorized():
                    return self.send(401, {})
                return self.send(
                    200, "<title>Tableau Fixture</title><p>Published Tableau view</p>", "text/html"
                )
            self.send(404, {})

        def native_authorized(self):
            token = state["native_token"]
            if state["native_auth"] == "cookie":
                return "tableau_native=" + token in self.headers.get("Cookie", "")
            return self.headers.get("Authorization") == token

        def do_POST(self):
            path = urlsplit(self.path).path
            state.setdefault("http_calls", []).append(("POST", path))
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or "{}")
            name = path.rsplit("/", 1)[-1]
            state["calls"].append((name, body))
            if state.get("native_auth"):
                state.setdefault("native_calls", []).append(("POST", path, dict(self.headers)))
                if (
                    name == "get-data-table-reader-page"
                    and state.get("expire_on_page") is not None
                    and (
                        not state.get("expire_worksheet")
                        or state["readers"][body["id"]].get("worksheet") == state["expire_worksheet"]
                    )
                ):
                    state["expire_on_page"] -= 1
                    if state["expire_on_page"] == 0:
                        state.pop("expire_on_page")
                        state["native_token"] += "-renewed"
                        if state.get("change_after_expiry"):
                            db.execute("UPDATE data SET name='Changed after expiry' WHERE ordinal=0")
                            db.commit()
                if not self.native_authorized() or state.get("deny_native"):
                    return self.send(state.get("native_code", 401), {"message": "authentication_required"})
                if "bootstrapSession" in path and state.get("native_redirect"):
                    return self.send(302, {}, headers={"Location": "/unrelated"})
            if state["auth"] and "tableau_fixture_auth=private" not in self.headers.get("Cookie", ""):
                return self.send(403, {"message": "PermissionDeniedException"})
            if "bootstrapSession" in path:
                return self.send(200, {})
            if "/startSession/" in path:
                return self.send(200, {})
            failure = state.get("metadata_failures", {}).get(name + ":" + str(body.get("field", "")))
            if failure:
                return self.send(*failure)
            if name in state.get("metadata_commands", {}):
                metadata = state["metadata_commands"][name]
                return self.send(200, metadata(body) if callable(metadata) else metadata)
            if name == "api-get-worksheet-logical-table-ids":
                if state["deny_underlying"]:
                    return self.send(403, {"message": "PermissionDeniedException"})
                return self.send(200, [{"id": "table-1", "caption": "Fixture records"}])
            if name == "api-get-categorical-filter-domain":
                if state.get("dependent"):
                    if state.get("domain_delay"):
                        time.sleep(state["domain_delay"])
                    if state.get("domain_entered"):
                        state["domain_entered"].set()
                        state["domain_release"].wait(timeout=30)
                    if state.get("domain_mode") == "rate":
                        return self.send(429, {"message": "429 rate limited"}, headers={"Retry-After": "30"})
                    if state.get("domain_mode") == "deny":
                        return self.send(403, {"message": "PermissionDeniedException"})
                    if state.get("domain_mode") == "empty":
                        return self.send(200, [])
                    query = body.get("query", {})
                    clauses, params = [], []
                    if body.get("type") == "relevant":
                        if query.get("parameters", {}).get("Region") == "north":
                            clauses.append("category='even'")
                        for field, values in query.get("filters", {}).items():
                            if field != body["field"] and values:
                                expression = (
                                    "category"
                                    if field == "Category"
                                    else "CASE ordinal%4 WHEN 0 THEN 'A' WHEN 2 THEN 'B' ELSE 'C' END"
                                )
                                clauses.append(expression + " IN (" + ",".join("?" for _ in values) + ")")
                                params.extend(values)
                    expression = (
                        "category"
                        if body["field"] == "Category"
                        else "CASE ordinal%4 WHEN 0 THEN 'A' WHEN 2 THEN 'B' ELSE 'C' END"
                    )
                    where = " WHERE " + " AND ".join(clauses) if clauses else ""
                    values = [
                        r[0]
                        for r in db.execute(
                            "SELECT DISTINCT " + expression + " FROM data" + where + " ORDER BY 1", params
                        )
                    ]
                    if state.get("domain_mode") == "changed" and body["field"] == "Category":
                        values.append("new-category")
                    if state.get("domain_mode") == "reordered":
                        values.reverse()
                    return self.send(200, values)
                return self.send(200, ["even", "odd"])
            if name in ("categorical-filter", "set-parameter-value", "activate-sheet"):
                if name == "set-parameter-value" and body["value"] == "north":
                    return self.send(400, {"message": "Aliased list parameters require their alias"})
                if name == "categorical-filter" and state["mode"] == "reset_parameter":
                    return self.send(200, {"resetRegion": "all"})
                return self.send(200, {"value": "all"} if state["mode"] == "clamp" else {})
            if name.startswith("create-") and name.endswith("-data-table-reader"):
                with lock:
                    if state["next_reader"] and state["mode"] == "change_on_next_reader":
                        db.execute("UPDATE data SET name='Changed' WHERE ordinal=1700")
                        db.commit()
                    params, where = [], ""
                    categories = body["query"]["filters"].get("Category", [])
                    if categories:
                        where = " WHERE category IN (" + ",".join("?" for _ in categories) + ")"
                        params.extend(categories)
                    category = state.get("worksheet_categories", {}).get(body.get("worksheet"))
                    if category:
                        where += (" AND " if where else " WHERE ") + "category=?"
                        params.append(category)
                    if state.get("dependent"):
                        clauses = []
                        if body["query"]["parameters"].get("Region") == "north":
                            clauses.append("category='even'")
                        cities = body["query"]["filters"].get("City", [])
                        if cities:
                            clauses.append(
                                "(CASE ordinal%4 WHEN 0 THEN 'A' WHEN 2 THEN 'B' ELSE 'C' END) IN ("
                                + ",".join("?" for _ in cities)
                                + ")"
                            )
                            params.extend(cities)
                        if clauses:
                            where += (" AND " if where else " WHERE ") + " AND ".join(clauses)
                    rows = db.execute(
                        "SELECT name,category,amount,nullable FROM data" + where + " ORDER BY ordinal", params
                    ).fetchall()
                    state["next_reader"] += 1
                    key = str(state["next_reader"])
                    size = min(body["size"], state["cap"])
                    state["readers"][key] = {
                        "rows": rows,
                        "size": size,
                        "mode": body["mode"],
                        "worksheet": body.get("worksheet"),
                    }
                return self.send(200, {"id": key, "total": len(rows), "pages": math.ceil(len(rows) / size)})
            if name == "get-data-table-reader-page":
                if state["mode"] == "rate_once" and body["page"] == 1:
                    state["mode"] = "normal"
                    return self.send(429, {"message": "429 rate limited"}, headers={"Retry-After": "2"})
                item = state["readers"][body["id"]]
                if state["slow"] and body["page"] > 0:
                    time.sleep(1)
                start = body["page"] * item["size"]
                rows = item["rows"][start : start + item["size"]]
                if state["mode"] == "short" and body["page"] == 1:
                    rows = rows[:-1]
                return self.send(
                    200,
                    {
                        "rows": rows,
                        "limited": state["mode"] == "limited",
                        "summary": item["mode"] == "summary",
                        "duplicateColumns": state["mode"] == "duplicate_columns",
                    },
                )
            if name == "release-data-table-reader":
                state["releases"] += 1
                return self.send(200, {})
            self.send(400, {"message": "Unsupported fixture command"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
        db.close()


def request(base, **kwargs):
    recipe = kwargs.pop(
        "recipe", CollectionRecipe(url=base + "/views/Fixture/View", required_fields=["/values/Name"])
    )
    return HarvestRequest(recipe=recipe, allow_private=True, browser="chromium", delay=0, **kwargs)


def rows(path):
    return [json.loads(line) for line in (path / "records.jsonl").read_text().splitlines()]


@pytest.mark.asyncio
async def test_summary_caps_resume_and_fresh_reader_reconciliation(tableau_site, tmp_path):
    base, state = tableau_site
    partial = await harvest(request(base, max_pages=2), tmp_path)
    assert partial["status"] == "partial" and partial["records"] == 74
    final = await harvest(request(base), tmp_path)
    assert final["status"] == "complete" and final["records"] == 2507
    assert final["coverage"] == "reader_pages_and_count_reconciled"
    assert [r["values"]["Name"] for r in rows(tmp_path)] == [f"Name {i:05}" for i in range(2507)]
    assert all(
        r["values"]["Nullable"] is None and r["formatted"]["Nullable"] == "Null" for r in rows(tmp_path)
    )
    assert final["adapter"]["replayed_pages_this_run"] == 70
    assert state["releases"] >= 3
    quality = json.loads((tmp_path / "tableau-field-profile.json").read_text())
    assert quality["fields"]["Nullable"]["null"] == 2507
    assert quality["fields"]["Amount"]["populated"] == 2507
    state["calls"].clear()
    assert (await harvest(request(base), tmp_path))["metrics"]["requests"] == 0
    assert not state["calls"]


@pytest.mark.asyncio
async def test_inventory_compilation_domains_and_filtered_collection(tableau_site, tmp_path):
    base, state = tableau_site
    result = await inspect_tableau(
        TableauInspectRequest(
            url=base + "/views/Fixture/View",
            browser="chromium",
            allow_private=True,
            delay=0,
            max_domain_values=1,
        ),
        tmp_path / "map",
    )
    assert result["status"] == "partial" and result["operations"] == 3
    assert any(d["reason"] == "filter_domain_partial" for d in result["deferred"])
    catalog = json.loads((tmp_path / "map/api-catalog.json").read_text())
    operation = next(o for o in catalog if o["request_shape"]["tableau"]["mode"] == "summary")
    recipe = compile_operation(ApiOperation.model_validate(operation))
    recipe.tableau.filters = [TableauFilter(field="Category", values=["even"])]
    recipe.tableau.parameters = {"Region": "north"}
    final = await harvest(request(base, recipe=recipe), tmp_path / "rows")
    assert final["status"] == "complete" and final["records"] == 1254
    assert [r["values"]["Name"] for r in rows(tmp_path / "rows")] == [
        f"Name {i:05}" for i in range(0, 2507, 2)
    ]
    creates = [b for n, b in state["calls"] if n.startswith("create-")]
    assert all(c["query"]["parameters"] == {"Region": "north"} for c in creates)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["underlying", "datasource"])
async def test_explicit_data_kind(tableau_site, tmp_path, mode):
    base, _ = tableau_site
    recipe = CollectionRecipe(url=base + "/views/Fixture/View", tableau={"mode": mode}, page_size=1000)
    result = await harvest(request(base, recipe=recipe), tmp_path)
    assert result["status"] == "complete" and result["records"] == 2507
    assert all(r["_tableau"]["kind"] == mode for r in rows(tmp_path))


@pytest.mark.asyncio
async def test_underlying_denial_is_not_silently_summary(tableau_site, tmp_path):
    base, state = tableau_site
    state["deny_underlying"] = True
    recipe = CollectionRecipe(url=base + "/views/Fixture/View", tableau={"mode": "underlying"})
    result = await harvest(request(base, recipe=recipe), tmp_path)
    assert result["status"] == "partial" and result["records"] == 0
    assert not any(name == "create-summary-data-table-reader" for name, _ in state["calls"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,reason",
    [
        ("limited", "tableau_page_count_limited_or_unknown"),
        ("short", "tableau_page_row_count_mismatch"),
        ("duplicate_columns", "tableau_duplicate_field_id"),
        ("change_on_next_reader", "tableau_reader_page_changed"),
    ],
)
async def test_invalid_pages_and_changed_verification(tableau_site, tmp_path, mode, reason):
    base, state = tableau_site
    state["mode"] = mode
    result = await harvest(request(base), tmp_path)
    assert result["status"] == "failed" and result["reason"] == reason


@pytest.mark.asyncio
async def test_changed_committed_prefix_on_resume(tableau_site, tmp_path):
    base, state = tableau_site
    await harvest(request(base, max_pages=2), tmp_path)
    state["db"].execute("UPDATE data SET name='Changed' WHERE ordinal=50")
    state["db"].commit()
    result = await harvest(request(base), tmp_path)
    assert result["status"] == "failed" and result["reason"] == "tableau_reader_page_changed"
    assert result["records"] == 74


@pytest.mark.asyncio
async def test_source_count_change_on_resume(tableau_site, tmp_path):
    base, state = tableau_site
    await harvest(request(base, max_pages=1), tmp_path)
    state["db"].execute("DELETE FROM data WHERE ordinal=2506")
    state["db"].commit()
    result = await harvest(request(base), tmp_path)
    assert result["status"] == "failed" and result["reason"] == "tableau_reader_count_or_selection_changed"


@pytest.mark.asyncio
async def test_empty_source(tableau_site, tmp_path):
    base, state = tableau_site
    state["db"].execute("DELETE FROM data")
    state["db"].commit()
    result = await harvest(request(base), tmp_path)
    assert result["status"] == "complete" and result["records"] == 0


@pytest.mark.asyncio
async def test_record_budget_and_required_fields(tableau_site, tmp_path):
    base, _ = tableau_site
    result = await harvest(request(base, max_records=50), tmp_path / "limited")
    assert result["status"] == "partial" and result["records"] == 37
    assert (await harvest(request(base), tmp_path / "limited"))["records"] == 2507
    recipe = CollectionRecipe(url=base + "/views/Fixture/View", required_fields=["/values/Nullable"])
    invalid = await harvest(request(base, recipe=recipe), tmp_path / "required")
    assert invalid["status"] == "failed" and invalid["records"] == 0


@pytest.mark.asyncio
async def test_static_discovery_compile(tableau_site):
    base, _ = tableau_site
    report = await discover(DiscoveryRequest(url=base + "/views/Fixture/View", allow_private=True, delay=0))
    op = next(o for o in report["api_catalog"] if "tableau" in o["request_shape"])
    assert compile_operation(ApiOperation.model_validate(op)).adapter == "tableau"


@pytest.mark.asyncio
async def test_checkpoint_corruption_rejected(tableau_site, tmp_path):
    base, _ = tableau_site
    await harvest(request(base, max_pages=1), tmp_path)
    with sqlite3.connect(tmp_path / "job.sqlite3") as db:
        db.execute("UPDATE pages SET rows_hash='changed' WHERE number=1")
    result = await harvest(request(base), tmp_path)
    assert result["status"] == "failed" and result["reason"] == "tableau_page_record_hash_mismatch"


@pytest.mark.asyncio
async def test_process_kill_resume(tableau_site, tmp_path):
    base, state = tableau_site
    state["slow"] = True
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "magic_scraper",
        "harvest",
        base + "/views/Fixture/View",
        "--browser",
        "chromium",
        "--allow-private",
        "--delay",
        "0",
        "--require",
        "/values/Name",
        "--out",
        str(tmp_path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    checkpoint = None
    try:
        for _ in range(400):
            if (tmp_path / "job.sqlite3").exists():
                with sqlite3.connect(tmp_path / "job.sqlite3") as db:
                    try:
                        checkpoint = json.loads(
                            db.execute("SELECT value FROM meta WHERE key='state'").fetchone()[0]
                        )
                    except (sqlite3.Error, TypeError):
                        pass
                if checkpoint and checkpoint["page_count"] == 1:
                    break
            await asyncio.sleep(0.02)
        assert checkpoint and checkpoint["row_count"] == 37
    finally:
        if process.returncode is None:
            process.kill()
        await process.communicate()
    state["slow"] = False
    result = await harvest(request(base), tmp_path)
    assert result["status"] == "complete" and result["records"] == 2507


@pytest.mark.asyncio
async def test_verification_phase_request_budget_resume(tableau_site, tmp_path):
    base, state = tableau_site
    state["cap"] = 1000
    recipe = CollectionRecipe(url=base + "/views/Fixture/View", page_size=1000)
    first = await harvest(request(base, recipe=recipe, max_requests=10), tmp_path)
    assert first["status"] == "partial" and first["records"] == 2507
    assert first["adapter"]["phase"] == "verify" and first["adapter"]["verified_pages"] == 1
    final = await harvest(request(base, recipe=recipe), tmp_path)
    assert final["status"] == "complete" and final["adapter"]["replayed_pages_this_run"] == 2


@pytest.mark.asyncio
async def test_profile_restores_cookie_for_tableau_session(tableau_site, tmp_path):
    from magic_scraper.sessions import PrepareSessionRequest, prepare_session

    base, state = tableau_site
    state["auth"] = True
    blocked = await harvest(request(base), tmp_path / "blocked")
    assert blocked["status"] == "partial" and blocked["records"] == 0
    profiles = tmp_path / "profiles"
    result = await prepare_session(
        PrepareSessionRequest(
            url=base + "/prepare",
            access_profile="tableau",
            profiles_dir=str(profiles),
            browser="chromium",
            allow_private=True,
            delay=0,
            ready_selector="#ready",
        )
    )
    assert result["status"] == "prepared"
    final = await harvest(
        request(base, access_profile="tableau", profiles_dir=str(profiles)), tmp_path / "private"
    )
    assert final["status"] == "complete" and final["records"] == 2507
    assert "tableau_fixture_auth" not in json.dumps([result, final])


@pytest.mark.asyncio
async def test_parameter_clamping_does_not_change_requested_scope(tableau_site, tmp_path):
    base, state = tableau_site
    state["mode"] = "clamp"
    recipe = CollectionRecipe(url=base + "/views/Fixture/View", tableau={"parameters": {"Region": "north"}})
    result = await harvest(request(base, recipe=recipe), tmp_path)
    assert result["status"] == "failed" and result["reason"] == "tableau:parameter_value_not_applied"
    assert result["records"] == 0


@pytest.mark.asyncio
async def test_page_and_cursor_transaction_rolls_back(tableau_site, tmp_path, monkeypatch):
    from magic_scraper.harvest import JobStore

    base, _ = tableau_site
    original = JobStore.set

    def injected(store, key, value):
        original(store, key, value)
        if key == "tableau" and value.get("schema"):
            raise sqlite3.OperationalError("injected transaction failure")

    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "set", injected)
        result = await harvest(request(base), tmp_path)
    assert result["status"] == "failed" and result["records"] == result["pages"] == 0
    with sqlite3.connect(tmp_path / "job.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM records").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM pages").fetchone()[0] == 0
    final = await harvest(request(base, retry_failed=True), tmp_path)
    assert final["status"] == "complete" and final["records"] == 2507


@pytest.mark.asyncio
async def test_sdk_page_byte_cap_is_reported_without_committing_rows(tableau_site, tmp_path):
    base, _ = tableau_site
    limited = await harvest(request(base, max_response_bytes=1024), tmp_path)
    assert limited["status"] == "partial" and limited["records"] == 0
    assert limited["reason"] == "tableau:bridge_response_byte_limit"
    assert (await harvest(request(base), tmp_path))["records"] == 2507


@pytest.mark.asyncio
async def test_complete_local_page_tampering_rejected_without_requests(tableau_site, tmp_path):
    base, state = tableau_site
    await harvest(request(base), tmp_path)
    with sqlite3.connect(tmp_path / "job.sqlite3") as db:
        db.execute("UPDATE pages SET rows_hash='bad' WHERE number=2")
    state["calls"].clear()
    with pytest.raises(ValueError, match="tableau_page_record_hash_mismatch"):
        await harvest(request(base), tmp_path)
    assert not state["calls"]


def test_duplicate_captions_use_field_ids_and_aggregates_keep_names():
    from magic_scraper.tableau import columns_schema

    result = columns_schema(
        [
            {"name": "Name", "id": "one", "type": "string"},
            {"name": "Name", "id": "two", "type": "string"},
            {"name": "ATTR(Contact Title)", "id": "three", "type": "string"},
        ]
    )
    assert [c["output_key"] for c in result] == ["Name [one]", "Name [two]", "ATTR(Contact Title)"]


def test_session_command_allowlist_and_redaction():
    from magic_scraper.tableau_browser import access_url, allowed_post

    base = "https://example.test/vizql/t/site/w/book/v/view/"
    assert allowed_post(base + "startSession/viewing")
    assert allowed_post(base + "bootstrapSession/sessions/private")
    assert allowed_post(base + "sessions/private/commands/tabdoc/get-data-table-reader-page")
    assert not allowed_post(base + "sessions/private/commands/tabdoc/save-workbook")
    assert not allowed_post("https://example.test/publish")
    assert "private" not in access_url(base + "sessions/private/commands/tabdoc/get-data-table-reader-page")


@pytest.mark.asyncio
async def test_retry_after_persists_without_a_profile(tableau_site, tmp_path):
    base, state = tableau_site
    state["mode"] = "rate_once"
    first = await harvest(request(base), tmp_path)
    assert first["status"] == "partial" and first["records"] == 37
    assert first["reason"] == "tableau:rate_limited"
    blocked = await harvest(request(base), tmp_path)
    assert blocked["reason"] == "retry_after_not_elapsed" and blocked["metrics"]["requests"] == 0
    await asyncio.sleep(max(0, first["retry_after_at"] - time.time()) + 0.05)
    final = await harvest(request(base), tmp_path)
    assert final["status"] == "complete" and final["records"] == 2507
