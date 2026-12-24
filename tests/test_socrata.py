"""SODA 2.1 and SODA3 against an independent SQLite-backed HTTP query service."""

import asyncio
import json
import re
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlencode, urlsplit

import pytest

from magic_scraper.discovery import discover
from magic_scraper.explore import ExploreRequest, explore
from magic_scraper.harvest import HarvestRequest, harvest
from magic_scraper.models import ApiOperation, DiscoveryRequest
from magic_scraper.recipes import CollectionRecipe, compile_operation
from magic_scraper.sessions import PrepareSessionRequest, prepare_session
from magic_scraper.socrata_spec import parse_query
from magic_scraper.urls import clean, resource_identity

DATASET = "abcd-1234"
TOKEN = "fixture-soda-app-token-private"


@pytest.fixture
def soda_site():
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.execute(
        "CREATE TABLE data(sid TEXT PRIMARY KEY, updated TEXT, name TEXT, category TEXT, amount INTEGER)"
    )
    db.executemany(
        "INSERT INTO data VALUES (?,?,?,?,?)",
        [
            (f"row-{i:06}", "2026-01-01T00:00:00.000Z", f"item {i}", "even" if i % 2 == 0 else "odd", i)
            for i in range(2507)
        ],
    )
    db.commit()
    lock = threading.Lock()
    state = {
        "calls": [],
        "cap": 37,
        "mode": "normal",
        "marker": 10,
        "schema_extra": False,
        "require_token": True,
        "row_calls": 0,
        "slow": False,
        "db": db,
        "strict_auth": False,
        "auth_hits": [],
        "token": TOKEN,
        "expire_after_rows": None,
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send(self, status, value, kind="application/json"):
            raw = (json.dumps(value) if kind == "application/json" else value).encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            path = urlsplit(self.path).path
            params = dict(parse_qsl(urlsplit(self.path).query))
            state["calls"].append(("GET", path, params))
            state["auth_hits"].append((path, self.headers.get("X-App-Token")))
            if path == "/robots.txt":
                return self.send(200, "User-agent: *\nDisallow:", "text/plain")
            if (
                state["strict_auth"]
                and path.startswith(("/resource/", "/api/"))
                and self.headers.get("X-App-Token") != state["token"]
            ):
                return self.send(401, {"error": True})
            if path in ("/prepare", "/d/" + DATASET):
                query = "SELECT * WHERE category = 'even' ORDER BY amount DESC LIMIT 37 OFFSET 37"
                script = (
                    "fetch('/api/v3/views/"
                    + DATASET
                    + "/query.json',{method:'POST',headers:{'Content-Type':'application/json','X-App-Token':'"
                    + state["token"]
                    + "'},body:JSON.stringify({query:"
                    + json.dumps(query)
                    + ",page:{pageNumber:2,pageSize:37},parameters:{region:'north'}})}).then(r=>r.json()).then(()=>{document.querySelector('#ready').hidden=false})"
                )
                return self.send(
                    200,
                    '<title>Socrata dataset</title><h1>Socrata fixture</h1><button id="show" onclick="'
                    + script.replace('"', "&quot;")
                    + '">Show dataset</button><p id="ready" hidden>Ready</p>'
                    + ("<script>" + script + "</script>" if path == "/prepare" else ""),
                    "text/html",
                )
            if path == "/api/views/" + DATASET + ".json":
                fields = [
                    {"id": i, "fieldName": name, "dataTypeName": "text" if name != "amount" else "number"}
                    for i, name in enumerate(("name", "category", "amount"))
                ]
                if state["schema_extra"]:
                    fields.append({"id": 9, "fieldName": "new", "dataTypeName": "text"})
                return self.send(
                    200,
                    {
                        "id": DATASET,
                        "name": "Fixture",
                        "viewType": "tabular",
                        "columns": fields,
                        "rowsUpdatedAt": state["marker"],
                        "viewLastModified": 100,
                        "query": {},
                    },
                )
            if path == "/resource/" + DATASET + ".json":
                sql = params.get("$query") or (
                    "SELECT "
                    + params.get("$select", "*")
                    + (" WHERE " + params["$where"] if params.get("$where") else "")
                    + (" ORDER BY " + params["$order"] if params.get("$order") else "")
                    + (" LIMIT " + params["$limit"] if params.get("$limit") else "")
                )
                return self.query(sql, params)
            self.send(404, {"error": True})

        def do_POST(self):
            path = urlsplit(self.path).path
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["calls"].append(("POST", path, body))
            state["auth_hits"].append((path, self.headers.get("X-App-Token")))
            if path != "/api/v3/views/" + DATASET + "/query.json":
                return self.send(404, {"error": True})
            if state["expire_after_rows"] == state["row_calls"]:
                state["token"] += "-renewed"
                state["expire_after_rows"] = None
            if state["require_token"] and self.headers.get("X-App-Token") != state["token"]:
                return self.send(401, {"error": True, "message": "application token required"})
            self.query(body["query"], body)

        def query(self, sql, options):
            count = bool(re.search(r"count\s*\(\s*\*\s*\)", sql, re.I))
            verify = sql.strip().lower().startswith("select :id,:updated_at")
            if not count and not verify:
                state["row_calls"] += 1
                if state["slow"] and state["row_calls"] > 1:
                    time.sleep(1)
            if state["mode"] == "ignore_cursor":
                sql = re.sub(r"(?:(?:\([^)]*\)) AND )?:id > '[^']*'", "1=1", sql)
            # Translate only system field identifiers; execute selection/filter/order with SQLite.
            sql = re.sub(r"SELECT\s+\*(?=\s|,|$)", "SELECT name,category,amount", sql, count=1, flags=re.I)
            sql = sql.replace(":updated_at", '"updated"').replace(":id", '"sid"')
            if re.search(r"\b(?:WHERE|ORDER BY|LIMIT)\b", sql, re.I):
                sql = re.sub(r"\b(WHERE|ORDER BY|LIMIT)\b", r"FROM data \1", sql, count=1, flags=re.I)
            else:
                sql += " FROM data"
            try:
                with lock:
                    cursor = db.execute(sql)
                    names = [d[0] for d in cursor.description]
                    rows = [dict(zip(names, r)) for r in cursor.fetchmany(1 if count else state["cap"])]
                    for row in rows:
                        if "sid" in row:
                            row[":id"] = row.pop("sid")
                        if "updated" in row:
                            row[":updated_at"] = row.pop("updated")
                    if count:
                        rows[0]["v3_count"] = str(rows[0]["v3_count"])
                    if state["mode"] == "missing_id" and rows and not count:
                        rows[0].pop(":id", None)
                    if state["mode"] == "duplicate" and rows and not count:
                        rows.append(dict(rows[0]))
                    if (
                        state["mode"] == "early_empty"
                        and not count
                        and ":id >" in options.get("$where", options.get("query", ""))
                    ):
                        rows = []
                    if state["mode"] == "swap_after_rows" and not count and not verify:
                        db.execute("UPDATE data SET sid='row-999999' WHERE sid='row-002506'")
                        db.commit()
                        state["mode"] = "normal"
                    if state["mode"] == "change_version_after_rows" and not count and not verify:
                        db.execute(
                            "UPDATE data SET updated='2026-02-01T00:00:00.000Z' WHERE sid='row-002506'"
                        )
                        db.commit()
                        state["mode"] = "normal"
                return self.send(200, rows)
            except sqlite3.Error as exc:
                self.send(400, {"error": True, "message": str(exc)})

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
        "recipe", CollectionRecipe(url=base + "/resource/" + DATASET + ".json", required_fields=["/name"])
    )
    return HarvestRequest(recipe=recipe, allow_private=True, delay=0, **kwargs)


def ids(path):
    return [json.loads(line)[":id"] for line in (path / "records.jsonl").read_text().splitlines()]


@pytest.mark.asyncio
async def test_soda2_server_caps_resume_and_version_id_reconciliation(soda_site, tmp_path):
    base, state = soda_site
    first = await harvest(request(base, max_pages=2), tmp_path)
    assert first["status"] == "partial" and first["records"] == 74
    final = await harvest(request(base), tmp_path)
    assert final["status"] == "complete" and final["coverage"] == "id_and_row_version_reconciled"
    assert ids(tmp_path) == [f"row-{i:06}" for i in range(2507)]
    assert final["adapter"]["rows_with_version"] == 2507
    assert final["adapter"]["observed_inventory_sha256"] == final["adapter"]["verified_inventory_sha256"]
    assert (await harvest(request(base), tmp_path))["metrics"]["requests"] == 0
    assert not any("$offset" in c[2] for c in state["calls"])


@pytest.mark.asyncio
async def test_soda3_prepared_app_token_capture_compile_and_collect(soda_site, tmp_path):
    base, state = soda_site
    profiles = tmp_path / "profiles"
    prepared = await prepare_session(
        PrepareSessionRequest(
            url=base + "/prepare",
            access_profile="soda",
            profiles_dir=str(profiles),
            credential_policy="legacy_origin",
            allow_private=True,
            delay=0,
            ready_selector="#ready",
            max_seconds=20,
        )
    )
    assert prepared["status"] == "prepared" and prepared["header_origin_count"] == 1
    result, report = await explore(
        ExploreRequest(
            url=base + "/d/" + DATASET,
            browser="chromium",
            access_profile="soda",
            profiles_dir=str(profiles),
            requests_dir=str(tmp_path / "requests"),
            allow_private=True,
            delay=0,
            max_states=2,
            max_actions=2,
            static_discovery=False,
        ),
        tmp_path / "explore",
    )
    op = next(ApiOperation.model_validate(o) for o in report["api_catalog"] if o["method"] == "POST")
    recipe = compile_operation(op, requests_dir=str(tmp_path / "requests"))
    assert recipe.read_only and recipe.request_ref and not recipe.json_body
    final = await harvest(
        request(
            base,
            recipe=recipe,
            access_profile="soda",
            profiles_dir=str(profiles),
            requests_dir=str(tmp_path / "requests"),
        ),
        tmp_path / "rows",
    )
    assert final["status"] == "complete" and final["records"] == 1254
    assert ids(tmp_path / "rows") == [f"row-{i:06}" for i in range(0, 2507, 2)]
    assert all(c[2].get("parameters") == {"region": "north"} for c in state["calls"] if c[0] == "POST")
    assert TOKEN not in json.dumps([prepared, result, report, final])


@pytest.mark.asyncio
async def test_soda3_direct_url_and_auth_required(soda_site, tmp_path):
    base, state = soda_site
    recipe = CollectionRecipe(url=base + "/api/v3/views/" + DATASET + "/query.json")
    missing = await harvest(request(base, recipe=recipe), tmp_path / "blocked")
    assert missing["status"] == "partial" and missing["reason"] == "fetch:authentication_required"
    state["require_token"] = False
    result = await harvest(request(base, recipe=recipe), tmp_path / "public-fixture")
    assert result["status"] == "complete" and result["records"] == 2507


@pytest.mark.asyncio
async def test_selected_fields_filters_and_observed_offset_reset(soda_site, tmp_path):
    base, state = soda_site
    recipe = CollectionRecipe(
        url=base
        + "/resource/"
        + DATASET
        + ".json?"
        + urlencode(
            {
                "$select": "name,amount",
                "$where": "category = 'even'",
                "$offset": 500,
                "$order": "amount DESC",
                "$limit": 10,
            }
        )
    )
    final = await harvest(request(base, recipe=recipe), tmp_path)
    assert final["status"] == "complete" and final["records"] == 1254
    assert all(
        set(json.loads(line)) == {"name", "amount", ":id", ":updated_at"}
        for line in (tmp_path / "records.jsonl").read_text().splitlines()
    )
    assert not any("$offset" in c[2] for c in state["calls"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,reason",
    [
        ("missing_id", "socrata_stable_row_id_missing_or_invalid"),
        ("duplicate", "socrata_duplicate_id_in_page"),
        ("ignore_cursor", "socrata_keyset_cursor_not_advancing"),
        ("early_empty", "socrata_early_pagination_end"),
    ],
)
async def test_invalid_rows_and_cursor_fail_closed(soda_site, tmp_path, mode, reason):
    base, state = soda_site
    state["mode"] = mode
    result = await harvest(request(base), tmp_path)
    assert result["status"] == "failed" and result["reason"] == reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change,reason",
    [
        ("schema", "socrata_schema_or_view_query_changed"),
        ("marker", "socrata_source_markers_changed"),
        ("count", "socrata_source_count_changed"),
        ("anchor", "source_anchor_changed_since_checkpoint"),
    ],
)
async def test_source_changes_on_resume(soda_site, tmp_path, change, reason):
    base, state = soda_site
    await harvest(request(base, max_pages=1), tmp_path)
    if change == "schema":
        state["schema_extra"] = True
    elif change == "marker":
        state["marker"] = 20
    else:
        state["db"].execute(
            "DELETE FROM data WHERE sid='row-002506'"
            if change == "count"
            else "UPDATE data SET name='changed' WHERE sid='row-000000'"
        )
        state["db"].commit()
    result = await harvest(request(base), tmp_path)
    assert result["status"] == "failed" and result["reason"] == reason


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["swap_after_rows", "change_version_after_rows"])
async def test_same_count_id_and_version_changes_are_detected(soda_site, tmp_path, mode):
    base, state = soda_site
    state["cap"] = 10000
    state["mode"] = mode
    recipe = CollectionRecipe(url=base + "/resource/" + DATASET + ".json", page_size=5000)
    result = await harvest(request(base, recipe=recipe), tmp_path)
    assert result["status"] == "failed"
    assert result["reason"] in ("socrata_rows_exceed_source_count", "socrata_id_or_row_version_changed")


@pytest.mark.asyncio
async def test_verification_request_budget_resume(soda_site, tmp_path):
    base, state = soda_site
    state["cap"] = 1000
    first = await harvest(request(base, max_requests=16), tmp_path)
    assert first["status"] == "partial" and first["records"] == 2507
    assert first["adapter"]["phase"] == "verify"
    final = await harvest(request(base), tmp_path)
    assert final["status"] == "complete" and final["records"] == 2507


@pytest.mark.asyncio
async def test_response_caps_and_inventory_record_limits(soda_site, tmp_path):
    base, state = soda_site
    state["cap"] = 500
    first = await harvest(request(base, max_inventory_ids=100), tmp_path / "rows")
    assert first["status"] == "partial" and first["reason"] == "socrata_inventory_budget_exhausted"
    second = await harvest(request(base, max_response_bytes=1500, max_records=50), tmp_path / "rows")
    assert second["status"] == "partial" and second["reason"] == "record_budget_exhausted"
    final = await harvest(request(base, max_response_bytes=1500), tmp_path / "rows")
    assert final["status"] == "complete" and final["records"] == 2507


@pytest.mark.asyncio
async def test_empty_dataset(soda_site, tmp_path):
    base, state = soda_site
    state["db"].execute("DELETE FROM data")
    state["db"].commit()
    result = await harvest(request(base), tmp_path)
    assert result["status"] == "complete" and result["records"] == 0
    assert result["coverage"] == "id_and_row_version_reconciled"


@pytest.mark.asyncio
async def test_metadata_and_landing_page_discovery(soda_site):
    base, _ = soda_site
    report = await discover(
        DiscoveryRequest(
            url=base + "/d/" + DATASET, allow_private=True, delay=0, max_pages=5, max_requests=20
        )
    )
    assert any("/resource/" in op["url"] for op in report["api_catalog"])
    assert any(op["method"] == "POST" and "/api/v3/" in op["url"] for op in report["api_catalog"])
    assert any("export.csv" in node["url"] for node in report["graph"]["nodes"])
    assert resource_identity(base + "/api/v3/views/" + DATASET + "/query.json") == {
        "platform": "socrata",
        "dataset": DATASET,
    }


@pytest.mark.parametrize(
    "query",
    [
        "DELETE FROM data",
        "SELECT count(*)",
        "SELECT * GROUP BY category",
        "SELECT * FROM other",
        "SELECT *; SELECT *",
        "SELECT * -- comment",
        "SELECT * |> SELECT *",
        "SELECT * WHERE name = 'broken",
        "SELECT * WHERE true WHERE false",
    ],
)
def test_unsupported_queries_are_rejected(query):
    with pytest.raises(ValueError, match="socrata"):
        parse_query(query)


def test_quoted_clause_text_and_soql_redaction():
    fields, where = parse_query(
        "SELECT name WHERE name = 'order by limit offset' ORDER BY name DESC LIMIT 10 OFFSET 9"
    )
    assert fields == ["name"] and where == "name = 'order by limit offset'"
    assert TOKEN not in json.dumps(clean({"query": "SELECT * WHERE name = '" + TOKEN + "'"}))


@pytest.mark.asyncio
async def test_cli_process_kill_and_resume(soda_site, tmp_path):
    base, state = soda_site
    state["slow"] = True
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "magic_scraper",
        "harvest",
        base + "/resource/" + DATASET + ".json",
        "--allow-private",
        "--ignore-robots",
        "--delay",
        "0",
        "--require",
        "/name",
        "--out",
        str(tmp_path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    saved = None
    try:
        for _ in range(300):
            if (tmp_path / "job.sqlite3").exists():
                with sqlite3.connect(tmp_path / "job.sqlite3") as db:
                    try:
                        saved = json.loads(
                            db.execute("SELECT value FROM meta WHERE key='state'").fetchone()[0]
                        )
                    except (sqlite3.Error, TypeError):
                        pass
                if saved and saved["page_count"] == 1:
                    break
            await asyncio.sleep(0.02)
        assert saved and saved["row_count"] == 37
    finally:
        if process.returncode is None:
            process.kill()
        await process.communicate()
    state["slow"] = False
    result = await harvest(request(base), tmp_path)
    assert result["status"] == "complete" and len(ids(tmp_path)) == 2507


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "version", "key", "cursor", "verify_count"])
async def test_partial_inventory_corruption_cannot_claim_completion(soda_site, tmp_path, damage):
    base, _ = soda_site
    await harvest(request(base, max_pages=1), tmp_path)
    with sqlite3.connect(tmp_path / "job.sqlite3") as db:
        if damage == "missing":
            db.execute("DELETE FROM socrata_inventory WHERE row_id=?", ('"row-000005"',))
        elif damage in ("version", "key"):
            column = "version" if damage == "version" else "record_key"
            db.execute(
                f"UPDATE socrata_inventory SET {column}=? WHERE row_id=?", ('"changed"', '"row-000005"')
            )
        else:
            spec = json.loads(db.execute("SELECT value FROM meta WHERE key='socrata'").fetchone()[0])
            spec["cursor" if damage == "cursor" else "verify_count"] = (
                "row-999999" if damage == "cursor" else 5
            )
            db.execute("UPDATE meta SET value=? WHERE key='socrata'", (json.dumps(spec),))
    result = await harvest(request(base), tmp_path)
    assert result["status"] == "failed" and result["records"] == 37
    assert result["reason"].startswith(("socrata_inventory_", "socrata_row_cursor_"))


@pytest.mark.asyncio
async def test_inventory_and_cursor_failure_rolls_back_entire_page(soda_site, tmp_path, monkeypatch):
    from magic_scraper.harvest import JobStore

    base, _ = soda_site
    original = JobStore.set

    def injected(store, key, value):
        original(store, key, value)
        if key == "socrata" and value.get("cursor") is not None:
            raise sqlite3.OperationalError("injected failure after rows, inventory and cursor writes")

    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "set", injected)
        failed = await harvest(request(base), tmp_path)
    assert failed["status"] == "failed" and failed["records"] == failed["pages"] == 0
    with sqlite3.connect(tmp_path / "job.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM socrata_inventory").fetchone()[0] == 0
        assert db.execute("SELECT value FROM meta WHERE key='anchor'").fetchone() is None
        assert (
            json.loads(db.execute("SELECT value FROM meta WHERE key='socrata'").fetchone()[0])["cursor"]
            is None
        )
    result = await harvest(request(base, retry_failed=True), tmp_path)
    assert result["status"] == "complete" and len(ids(tmp_path)) == 2507


@pytest.mark.asyncio
async def test_completed_inventory_corruption_rejected_on_local_export(soda_site, tmp_path):
    base, state = soda_site
    await harvest(request(base), tmp_path)
    state["calls"].clear()
    with sqlite3.connect(tmp_path / "job.sqlite3") as db:
        db.execute(
            "UPDATE socrata_inventory SET version='null' WHERE phase='verify' AND row_id=?", ('"row-000005"',)
        )
    with pytest.raises(ValueError, match="socrata_inventory_checkpoint_changed"):
        await harvest(request(base), tmp_path)
    assert not state["calls"]


def test_redacted_soql_queries_keep_distinct_operation_signatures():
    from magic_scraper.apis import ApiCatalog, Candidate
    from magic_scraper.graph import SiteGraph

    catalog = ApiCatalog(SiteGraph(), 20)
    for method in ("GET", "POST"):
        operations = []
        for column in ("name", "amount"):
            url = "https://example.test/resource/abcd-1234.json"
            body = {"query": "SELECT " + column} if method == "POST" else {}
            if method == "GET":
                url += "?" + urlencode({"$query": "SELECT " + column})
            operations.append(catalog.add(Candidate(url, method=method, body=body), "fixture", "fixture"))
        assert operations[0].id != operations[1].id
        assert "SELECT" not in json.dumps([o.model_dump() for o in operations])
