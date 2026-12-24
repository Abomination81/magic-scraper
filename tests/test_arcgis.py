"""ArcGIS fixtures deliberately cap IDs/features and change memberships without changing counts."""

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
from magic_scraper.harvest import HarvestRequest, harvest
from magic_scraper.models import ApiOperation, DiscoveryRequest
from magic_scraper.recipes import CollectionRecipe, compile_operation


@pytest.fixture
def arcgis_site():
    ids = [10 + i * 3 for i in range(2507)]
    state = {
        "ids": ids,
        "calls": [],
        "id_cap": 73,
        "feature_cap": 35,
        "marker": 100,
        "mode": "normal",
        "schema_extra": False,
        "historic": False,
        "ordered": True,
        "feature_calls": 0,
        "slow": False,
        "auth": {},
        "auth_hits": [],
        "expire_after": None,
        "auth_mode": "header",
        "wire": [],
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            self._post_params = dict(
                parse_qsl(
                    self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode(),
                    keep_blank_values=True,
                )
            )
            self.do_GET()

        def do_GET(self):
            parsed = urlsplit(self.path)
            params = {k.lower(): v for k, v in parse_qsl(parsed.query)}
            posted = getattr(self, "_post_params", {})
            params.update({k.lower(): v for k, v in posted.items()})
            state["wire"].append((self.command, self.path, dict(self.headers), posted))
            state["calls"].append((parsed.path, params))
            state["auth_hits"].append((parsed.path, self.headers.get("Authorization")))
            status = 200
            layer = re.search(r"/FeatureServer/([01])(?:/query)?$", parsed.path)
            if layer and state["auth"]:
                scope = layer[1]
                if params.get("objectids") and state["expire_after"] == state["feature_calls"]:
                    state["auth"][scope] += "-renewed"
                    state["expire_after"] = None
                credential = (
                    params.get("token")
                    if state["auth_mode"] == "query"
                    else posted.get("token")
                    if state["auth_mode"] == "form"
                    else self.headers.get("X-Esri-Authorization", "").removeprefix("Bearer ")
                    if state["auth_mode"] == "esri_header"
                    else self.headers.get("Authorization")
                )
                unauthorized = credential != state["auth"][scope]
            else:
                unauthorized = False
            if parsed.path == "/prepare":
                source = state["prepare_source"]
                mode = state["auth_mode"]
                token = state["auth"]["0"] if not state.get("bad_renewal") else "wrong-renewal"
                args = {"headers": {"Authorization": token}}
                if mode == "query":
                    source += ("&" if "?" in source else "?") + urlencode({"token": token})
                    args = {}
                elif mode == "form":
                    args = {
                        "method": "POST",
                        "headers": {"Content-Type": "application/x-www-form-urlencoded"},
                        "body": urlencode({**state["prepare_body"], "token": token}),
                    }
                elif mode == "esri_header":
                    args = {"headers": {"X-Esri-Authorization": "Bearer " + token}}
                body = (
                    '<title>Session</title><p id="ready" hidden>Ready</p><script>fetch('
                    + json.dumps(source)
                    + ","
                    + json.dumps(args)
                    + ').then(()=>document.querySelector("#ready").hidden=false)</script>'
                )
            elif unauthorized:
                body = {"error": {"code": state.get("auth_code", 498), "message": "invalid token"}}
            elif parsed.path == "/robots.txt":
                body = "User-agent: *\nDisallow:"
            elif parsed.path == "/webmap":
                body = {
                    "operationalLayers": [
                        {
                            "layers": [
                                {
                                    "url": f"http://127.0.0.1:{self.server.server_port}/arcgis/rest/services/Fixture/FeatureServer/0"
                                }
                            ]
                        }
                    ]
                }
            elif parsed.path.endswith("/FeatureServer"):
                body = {"layers": [{"id": 0, "name": "Products"}], "tables": [{"id": 1, "name": "Related"}]}
            elif re.search(r"/FeatureServer/[01]$", parsed.path):
                body = {
                    "objectIdField": "OID",
                    "name": "Products",
                    "capabilities": "Query",
                    "maxRecordCount": 200,
                    "type": "Feature Layer",
                    "fields": [
                        {"name": "OID", "type": "esriFieldTypeOID"},
                        {"name": "name", "type": "esriFieldTypeString"},
                    ],
                    "advancedQueryCapabilities": {"supportsOrderBy": state["ordered"]},
                    "archivingInfo": {"supportsQueryWithHistoricMoment": state["historic"]},
                    "geometryType": "esriGeometryPoint",
                    "extent": {"spatialReference": {"wkid": 4326}},
                    "editingInfo": {"lastEditDate": state["marker"]},
                    "hasAttachments": True,
                    "relationships": [{"id": 0, "relatedTableId": 1}],
                }
                if state["schema_extra"]:
                    body["fields"].append({"name": "extra", "type": "esriFieldTypeInteger"})
                if state["mode"] == "hashed":
                    body["uniqueIdInfo"] = {"OIDFieldContainsHashValue": True}
            elif re.search(r"/FeatureServer/[01]/query$", parsed.path):
                selected = sorted(state["ids"])
                where = params.get("where", "1=1")
                if "category='even'" in where:
                    selected = [i for i in selected if i % 2 == 0]
                if where == "1=0":
                    selected = []
                lower = re.search(r"OID >= (-?\d+)", where)
                upper = re.search(r"OID <= (-?\d+)", where)
                if lower:
                    selected = [i for i in selected if i >= int(lower[1])]
                if upper:
                    selected = [i for i in selected if i <= int(upper[1])]
                if params.get("objectids"):
                    selected = [i for i in selected if i in set(map(int, params["objectids"].split(",")))]
                if params.get("returncountonly") == "true":
                    body = {"count": len(selected)}
                elif params.get("returnidsonly") == "true":
                    body = {
                        "objectIdFieldName": "OID",
                        "objectIds": selected[: state["id_cap"]],
                        "exceededTransferLimit": len(selected) > state["id_cap"],
                    }
                    if state["mode"] == "duplicate_ids" and body["objectIds"]:
                        body["objectIds"][-1] = body["objectIds"][0]
                else:
                    if params.get("orderbyfields", "").endswith("DESC"):
                        selected.reverse()
                    cap = min(
                        int(params.get("resultrecordcount", state["feature_cap"])), state["feature_cap"]
                    )
                    truncated = len(selected) > cap
                    selected = selected[:cap]
                    if params.get("objectids"):
                        state["feature_calls"] += 1
                        if state["slow"] and state["feature_calls"] > 1:
                            time.sleep(1)
                        if state["mode"] == "missing" and selected:
                            selected = selected[:-1]
                        if state["mode"] == "extra" and selected:
                            selected[-1] = 999999
                    features = [
                        {
                            "attributes": {
                                "OID": i,
                                "name": ("changed" if state["mode"] == "anchor" else "product") + str(i),
                            },
                            "geometry": {"x": i, "y": 1},
                        }
                        for i in selected
                    ]
                    if params.get("returngeometry") == "false":
                        for feature in features:
                            feature.pop("geometry")
                    if state["mode"] == "duplicate_features" and features and params.get("objectids"):
                        features.append(features[0])
                    body = {"features": features, "exceededTransferLimit": truncated}
                    if state["mode"] == "swap_after_features" and params.get("objectids"):
                        old = state["swap_id"]
                        state["ids"] = [i for i in state["ids"] if i != old] + [old + 1]
                        state["mode"] = "normal"
            else:
                status, body = 404, {"error": "not found"}
            raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header(
                "Content-Type",
                "text/html"
                if parsed.path == "/prepare"
                else "text/plain"
                if isinstance(body, str)
                else "application/json",
            )
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/arcgis/rest/services/Fixture/FeatureServer", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def request(base, **kwargs):
    recipe = kwargs.pop("recipe", CollectionRecipe(url=base + "/0", required_fields=["/attributes/name"]))
    return HarvestRequest(recipe=recipe, allow_private=True, delay=0, arcgis_partition_size=200, **kwargs)


def output_ids(directory):
    return [
        json.loads(line)["attributes"]["OID"]
        for line in (directory / "records.jsonl").read_text().splitlines()
    ]


@pytest.mark.asyncio
async def test_id_partition_caps_adaptive_features_resume_and_reconciliation(arcgis_site, tmp_path):
    base, state = arcgis_site
    first = await harvest(request(base, max_pages=2), tmp_path)
    assert first["status"] == "partial" and first["records"] == 50
    assert first["adapter"]["phase"] == "features" and not first["adapter"]["id_universe_reconciled"]
    result = await harvest(request(base), tmp_path)
    assert result["status"] == "complete" and result["coverage"] == "id_universe_reconciled"
    assert result["records"] == 2507 and result["resume_anchor_checks"] == 1
    assert output_ids(tmp_path) == state["ids"]
    assert result["snapshot_consistency"] == "observed_edit_marker_consistent"
    before = len(state["calls"])
    assert (await harvest(request(base), tmp_path))["metrics"]["requests"] == 0
    assert len(state["calls"]) == before


@pytest.mark.asyncio
async def test_inventory_request_budget_resumes_partitions(arcgis_site, tmp_path):
    base, state = arcgis_site
    first = await harvest(request(base, max_requests=14), tmp_path)
    assert first["status"] == "partial" and first["records"] == 0
    assert first["adapter"]["pending_inventory_partitions"] > 0
    assert first["reason"] == "request_or_byte_budget_exhausted"
    result = await harvest(request(base), tmp_path)
    assert result["status"] == "complete" and output_ids(tmp_path) == state["ids"]


@pytest.mark.asyncio
async def test_preserves_filters_and_adds_oid_to_selected_fields(arcgis_site, tmp_path):
    base, state = arcgis_site
    recipe = CollectionRecipe(
        url=base
        + "/0/query?"
        + urlencode(
            {
                "where": "category='even'",
                "outFields": "name",
                "returnGeometry": "false",
                "time": "1,2",
                "resultOffset": "600",
                "resultRecordCount": "15",
            }
        )
    )
    result = await harvest(request(base, recipe=recipe), tmp_path)
    assert result["status"] == "complete"
    assert output_ids(tmp_path) == [i for i in state["ids"] if i % 2 == 0]
    feature_calls = [p for path, p in state["calls"] if path.endswith("/query") and p.get("objectids")]
    assert all(
        p["where"] == "category='even'" and p["time"] == "1,2" and p["outfields"] == "name,OID"
        for p in feature_calls
    )
    assert all("resultoffset" not in p for _, p in state["calls"])
    assert all(
        "geometry" not in json.loads(line) for line in (tmp_path / "records.jsonl").read_text().splitlines()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,reason",
    [
        ("missing", "arcgis_missing_or_truncated_requested_id"),
        ("extra", "arcgis_unrequested_feature_id"),
        ("duplicate_ids", "arcgis_duplicate_or_out_of_range_ids"),
        ("duplicate_features", "arcgis_duplicate_feature_id"),
        ("hashed", "arcgis_hashed_object_ids_not_supported"),
    ],
)
async def test_never_completes_bad_inventories_or_features(arcgis_site, tmp_path, mode, reason):
    base, state = arcgis_site
    state["mode"] = mode
    result = await harvest(request(base), tmp_path)
    assert result["status"] == "failed" and result["reason"] == reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change,reason",
    [
        ("count", "arcgis_source_count_changed"),
        ("marker", "arcgis_layer_edit_marker_changed"),
        ("schema", "arcgis_layer_schema_changed"),
        ("anchor", "source_anchor_changed_since_checkpoint"),
    ],
)
async def test_source_change_on_resume(arcgis_site, tmp_path, change, reason):
    base, state = arcgis_site
    await harvest(request(base, max_pages=1), tmp_path)
    if change == "count":
        state["ids"] = state["ids"][:-1]
    elif change == "marker":
        state["marker"] = 200
    elif change == "schema":
        state["schema_extra"] = True
    else:
        state["mode"] = "anchor"
    result = await harvest(request(base), tmp_path)
    assert result["status"] == "failed" and result["reason"] == reason


@pytest.mark.asyncio
async def test_same_count_membership_change_detected_in_final_inventory(arcgis_site, tmp_path):
    base, state = arcgis_site
    state.update(ids=state["ids"][:30], feature_cap=100, id_cap=100)
    original = list(state["ids"])
    state["mode"] = "swap_after_features"
    state["swap_id"] = original[-1]
    result = await harvest(request(base), tmp_path)
    assert len(state["ids"]) == len(original) == result["records"]
    assert result["status"] == "failed" and result["reason"] == "arcgis_id_universe_changed_or_incomplete"


@pytest.mark.asyncio
async def test_empty_and_64bit_id_sources(arcgis_site, tmp_path):
    base, state = arcgis_site
    state["ids"] = []
    assert (await harvest(request(base), tmp_path / "empty"))["coverage"] == "id_universe_reconciled"
    state["ids"] = [2**53 + 17, 2**63 - 2]
    result = await harvest(request(base), tmp_path / "large")
    assert result["status"] == "complete" and output_ids(tmp_path / "large") == state["ids"]


@pytest.mark.asyncio
async def test_inventory_limit_and_historic_contract(arcgis_site, tmp_path):
    base, state = arcgis_site
    result = await harvest(request(base, max_inventory_ids=10), tmp_path / "limit")
    assert result["status"] == "partial" and result["reason"] == "arcgis_inventory_budget_exhausted"
    assert (await harvest(request(base), tmp_path / "limit"))["status"] == "complete"
    recipe = CollectionRecipe(url=base + "/0?historicMoment=123456")
    assert (await harvest(request(base, recipe=recipe), tmp_path / "invalid"))[
        "reason"
    ] == "arcgis_historic_moment_not_supported"
    state.update(historic=True, ids=state["ids"][:2])
    result = await harvest(request(base, recipe=recipe), tmp_path / "historic")
    assert (
        result["status"] == "complete"
        and result["snapshot_consistency"] == "historic_moment_requested_supported"
    )


@pytest.mark.asyncio
async def test_discovery_service_layers_tables_relationships_and_compilation(arcgis_site, tmp_path):
    base, _ = arcgis_site
    report = await discover(
        DiscoveryRequest(url=base, allow_private=True, delay=0, max_pages=6, max_requests=25)
    )
    operations = [ApiOperation.model_validate(o) for o in report["api_catalog"]]
    query = next(o for o in operations if "/0/query?" in o.url)
    recipe = compile_operation(query)
    assert recipe.row_path == "/features"
    assert any("queryAttachments" in o.url and o.unresolved for o in operations)
    result = await harvest(request(base, recipe=recipe), tmp_path)
    assert result["records"] == 2507 and result["coverage"] == "id_universe_reconciled"


@pytest.mark.asyncio
async def test_cli_and_actual_process_kill_resume(arcgis_site, tmp_path):
    base, state = arcgis_site
    state.update(slow=True, id_cap=5000, feature_cap=200)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "magic_scraper",
        "harvest",
        base + "/0",
        "--allow-private",
        "--ignore-robots",
        "--delay",
        "0",
        "--require",
        "/attributes/name",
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
        assert saved and saved["row_count"] == 200
    finally:
        if process.returncode is None:
            process.kill()
        await process.communicate()
    state["slow"] = False
    result = await harvest(request(base), tmp_path)
    assert result["status"] == "complete" and output_ids(tmp_path) == state["ids"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query",
    [
        "outStatistics=x",
        "returnDistinctValues=true",
        "unknownFilter=yes",
        "where=1%3D1&where=1%3D0",
        "resultType=tile",
    ],
)
async def test_rejects_unsupported_contracts(arcgis_site, tmp_path, query):
    base, state = arcgis_site
    with pytest.raises(ValueError, match="arcgis"):
        await harvest(request(base, recipe=CollectionRecipe(url=base + "/0?" + query)), tmp_path)
    assert not state["calls"]


@pytest.mark.asyncio
async def test_response_caps_shrink_id_and_feature_requests(arcgis_site, tmp_path):
    base, state = arcgis_site
    state.update(id_cap=10000, feature_cap=200)
    result = await harvest(request(base, max_response_bytes=1500), tmp_path)
    assert result["status"] == "complete" and output_ids(tmp_path) == state["ids"]
    assert any(f["reason"] == "fetch:truncated" for f in result["recent_failures"])


@pytest.mark.asyncio
async def test_inventory_checkpoint_tampering_is_detected(arcgis_site, tmp_path):
    base, _ = arcgis_site
    await harvest(request(base, max_pages=1), tmp_path)
    with sqlite3.connect(tmp_path / "job.sqlite3") as db:
        db.execute("UPDATE arcgis_ids SET record_key='wrong' WHERE phase='initial' AND oid=10")
    result = await harvest(request(base), tmp_path)
    assert result["status"] == "failed" and result["reason"] == "arcgis_inventory_checkpoint_key_mismatch"


@pytest.mark.asyncio
async def test_no_ordering_capability_uses_bounded_integer_partitions(arcgis_site, tmp_path):
    base, state = arcgis_site
    state.update(ids=[-10, 0, 2**31, 2**62], ordered=False, id_cap=1)
    result = await harvest(request(base), tmp_path)
    assert result["status"] == "complete" and output_ids(tmp_path) == state["ids"]
    assert not any(p.get("orderbyfields") for _, p in state["calls"])


@pytest.mark.asyncio
async def test_webmap_reveals_underlying_layer_queries(arcgis_site):
    base, _ = arcgis_site
    parsed = urlsplit(base)
    report = await discover(
        DiscoveryRequest(
            url=f"{parsed.scheme}://{parsed.netloc}/webmap",
            allow_private=True,
            delay=0,
            max_pages=6,
            max_requests=25,
        )
    )
    assert any("/0/query?" in op["url"] for op in report["api_catalog"])


@pytest.mark.asyncio
async def test_anchor_request_filter_tampering_is_rejected(arcgis_site, tmp_path):
    base, state = arcgis_site
    await harvest(request(base, max_pages=1), tmp_path)
    before = state["feature_calls"]
    with sqlite3.connect(tmp_path / "job.sqlite3") as db:
        anchor = json.loads(db.execute("SELECT value FROM meta WHERE key='anchor'").fetchone()[0])
        anchor["url"] = anchor["url"].replace("where=1%3D1", "where=1%3D0")
        db.execute("UPDATE meta SET value=? WHERE key='anchor'", (json.dumps(anchor),))
    result = await harvest(request(base), tmp_path)
    assert result["status"] == "failed" and result["reason"] == "arcgis_anchor_request_changed"
    assert state["feature_calls"] == before
