"""Native relationship graph against a real bounded HTTP service and SQLite."""

import asyncio
import json
import re
import sqlite3
import sys
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
from filelock import FileLock

from magic_scraper.discovery import discover
from magic_scraper.harvest import HarvestRequest, harvest
from magic_scraper.models import DiscoveryRequest
from magic_scraper.related import RelatedRequest, harvest_related
from magic_scraper.reconcile import ReconcileRequest, reconcile
from magic_scraper.sessions import ProfileLease
from magic_scraper.urls import origin
from test_file_batch import rows


@pytest.fixture
def related_site():
    state = {
        "calls": [],
        "cap": 7,
        "native_counts": True,
        "mode": "normal",
        "marker": 100,
        "relation_calls": Counter(),
        "size": 73,
        "extra_text": "",
    }
    roots = [7, 13, 31]

    def ids(layer):
        return (
            roots
            if layer == 0
            else [101 + 3 * i for i in range(state["size"])]
            if layer == 1
            else [8001, 8019]
        )

    def links(layer, oid, rid):
        if layer == 0:
            if rid == 1:
                return ids(2) if oid == 7 else []
            return ids(1) if oid in (7, 13) else []
        if layer == 1:
            return [7, 13]
        return []

    def feature(layer, oid):
        return {
            "attributes": {
                "OID": oid,
                "name": f"layer-{layer}-item-{oid}",
                "value": oid * 2,
                "notes": state["extra_text"],
            },
            "geometry": {"x": oid, "y": layer},
        }

    def metadata(layer):
        return {
            "objectIdField": "OID",
            "name": f"Layer {layer}",
            "type": "Feature Layer",
            "capabilities": "Query",
            "maxRecordCount": state["cap"],
            "fields": [
                {"name": "OID", "type": "esriFieldTypeOID"},
                {"name": "name", "type": "esriFieldTypeString"},
                {"name": "value", "type": "esriFieldTypeInteger"},
                {"name": "notes", "type": "esriFieldTypeString"},
            ],
            "geometryType": "esriGeometryPoint",
            "extent": {"spatialReference": {"wkid": 4326}},
            "advancedQueryCapabilities": {
                "supportsOrderBy": True,
                "supportsAdvancedQueryRelated": state["native_counts"],
            },
            "editingInfo": {"lastEditDate": state["marker"]},
            "relationships": [
                {"id": 0, "name": "children", "relatedTableId": 1},
                {"id": 1, "name": "tags", "relatedTableId": 2},
            ]
            if layer == 0
            else [{"id": 0, "name": "parents", "relatedTableId": 0}]
            if layer == 1
            else [],
        }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            u = urlsplit(self.path)
            q = {k.lower(): v[0] for k, v in parse_qs(u.query).items()}
            if state.get("record_calls", True):
                state["calls"].append((u.path, q, dict(self.headers)))
            status, headers = 200, {}
            if u.path == "/robots.txt":
                data = "User-agent: *\nDisallow:\n"
            else:
                match = re.search(
                    r"/(?:FeatureServer|MapServer)/(\d+)(?:/(query|queryRelatedRecords))?$", u.path
                )
                if not match:
                    data = {"error": {"code": 404, "message": "unknown route"}}
                else:
                    layer, operation = int(match[1]), match[2]
                    if operation is None:
                        data = metadata(layer)
                    elif operation == "query":
                        selected = ids(layer)
                        if q.get("where") == "1=0":
                            selected = []
                        if q.get("objectids"):
                            selected = [i for i in selected if i in set(map(int, q["objectids"].split(",")))]
                        if q.get("returncountonly") == "true":
                            data = {"count": len(selected)}
                        elif q.get("returnidsonly") == "true":
                            data = {"objectIdFieldName": "OID", "objectIds": selected}
                        else:
                            if q.get("orderbyfields", "").endswith("DESC"):
                                selected = selected[::-1]
                            cap = int(q.get("resultrecordcount", 10000))
                            data = {
                                "features": [feature(layer, i) for i in selected[:cap]],
                                "exceededTransferLimit": len(selected) > cap,
                            }
                    else:
                        oid, rid = int(q["objectids"]), int(q["relationshipid"])
                        selected = links(layer, oid, rid)
                        target = 2 if layer == 0 and rid == 1 else 1 if layer == 0 else 0
                        if (
                            state["mode"] == "auth"
                            and self.headers.get("Authorization") != "Bearer fixture-related"
                        ):
                            data = {"error": {"code": 499, "message": "Token required"}}
                        elif state["mode"] == "rate":
                            status, headers, data = 429, {"Retry-After": "60"}, {"error": "limited"}
                        elif q.get("returncountonly") == "true":
                            if not state["native_counts"]:
                                data = {"error": {"code": 400, "message": "Unsupported count"}}
                            else:
                                data = {"relatedRecordGroups": [{"objectId": oid, "count": len(selected)}]}
                        else:
                            expression = q.get("definitionexpression", "")
                            lower = re.search(r"OID >= (-?\d+)", expression)
                            upper = re.search(r"OID <= (-?\d+)", expression)
                            if lower and state["mode"] != "ignore_filter":
                                selected = [i for i in selected if i >= int(lower[1])]
                            if upper and state["mode"] != "ignore_filter":
                                selected = [i for i in selected if i <= int(upper[1])]
                            key = (layer, oid, rid, expression)
                            state["relation_calls"][key] += 1
                            original = list(selected)
                            returned = selected[: state["cap"]]
                            records = [feature(target, i) for i in returned]
                            if state["mode"] == "duplicate" and records:
                                records.append(records[0])
                            if (
                                state["mode"] == "change_on_verify"
                                and state["relation_calls"][key] >= 2
                                and records
                            ):
                                records[0]["attributes"]["name"] = "changed"
                            if (
                                state["mode"] == "remove_on_verify"
                                and state["relation_calls"][key] >= 2
                                and records
                            ):
                                records = records[:-1]
                            if (
                                state["mode"] == "swap_on_verify"
                                and state["relation_calls"][key] >= 2
                                and records
                            ):
                                records[0]["attributes"]["OID"] += 1
                            data = {
                                "geometryType": "esriGeometryPoint",
                                "spatialReference": {"wkid": 4326},
                                "relatedRecordGroups": [{"objectId": oid, "relatedRecords": records}]
                                if records
                                else [],
                            }
                            if state["mode"] != "silent_cap":
                                data["exceededTransferLimit"] = len(original) > state["cap"]
                            if state["mode"] == "wrong_parent" and data["relatedRecordGroups"]:
                                data["relatedRecordGroups"][0]["objectId"] = 999
            raw = data.encode() if isinstance(data, str) else json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/plain" if isinstance(data, str) else "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/FeatureServer/0", state, feature
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


async def seed(site, path, empty=False):
    url = site[0] + ("?where=1%3D0" if empty else "")
    result = await harvest(HarvestRequest(recipe={"url": url}, allow_private=True, delay=0), path)
    assert result["status"] == "complete", result
    return path


def request(source, **values):
    return RelatedRequest(source_dir=str(source), allow_private=True, delay=0, **values)


async def test_related_graph_exact_edges_cycles_and_resume(related_site, tmp_path):
    source = await seed(related_site, tmp_path / "source")
    out = tmp_path / "graph"
    first = await harvest_related(request(source, max_nodes_per_run=1), out)
    assert not first["accepted"] and first["expanded_nodes"] == 1, first
    final = await harvest_related(request(source), out)
    assert final["accepted"], final
    assert (final["nodes"], final["records"], final["edges"], final["expanded_nodes"]) == (78, 77, 294, 78)
    assert final["depth_boundary_nodes"] == 0 and final["pending_nodes"] == 0
    records = rows(out / "records.jsonl")
    for item in records:
        layer = int(item["_relation"]["layer"].rsplit("/", 1)[1])
        oid = item["_relation"]["object_id"]
        assert item["record"] == related_site[2](layer, oid)
    edges = rows(out / "edges.jsonl")
    assert (
        len(
            {
                (
                    r["source_layer"],
                    r["source_object_id"],
                    r["relationship_id"],
                    r["target_layer"],
                    r["target_object_id"],
                )
                for r in edges
            }
        )
        == 294
    )
    assert all(r["verified"] for r in edges)
    old = (out / "records.jsonl").read_bytes()
    calls = len(related_site[1]["calls"])
    reused = await harvest_related(request(source), out)
    assert reused["accepted"] and reused["requests_this_run"] == 0 and len(related_site[1]["calls"]) == calls
    assert (out / "records.jsonl").read_bytes() == old


@pytest.mark.parametrize("native_counts", [True, False])
async def test_silent_server_caps_and_nonconsecutive_ids(related_site, tmp_path, native_counts):
    related_site[1].update(native_counts=native_counts, mode="silent_cap")
    source = await seed(related_site, tmp_path / "source")
    result = await harvest_related(request(source, depth=1), tmp_path / "graph")
    assert result["accepted"] and result["edges"] == 148, result
    assert bool(result["scans_with_native_count"]) == native_counts


@pytest.mark.parametrize(
    "mode",
    ["duplicate", "wrong_parent", "ignore_filter", "change_on_verify", "remove_on_verify", "swap_on_verify"],
)
async def test_response_errors_never_accept(related_site, tmp_path, mode):
    source = await seed(related_site, tmp_path / "source")
    related_site[1]["mode"] = mode
    result = await harvest_related(request(source, depth=1), tmp_path / "graph")
    assert not result["accepted"] and result["reason"], result


@pytest.mark.parametrize(
    "target", ["record", "edge", "range", "missing_range", "root", "layer", "depth", "expanded"]
)
async def test_checkpoint_corruption_is_rejected(related_site, tmp_path, target):
    source = await seed(related_site, tmp_path / "source")
    out = tmp_path / "graph"
    assert (await harvest_related(request(source, depth=1), out))["accepted"]
    with sqlite3.connect(out / "relations.sqlite3") as db:
        db.execute(
            {
                "record": "UPDATE nodes SET body='{}' WHERE body IS NOT NULL",
                "edge": "UPDATE edges SET hash='bad'",
                "range": "UPDATE ranges SET hash='bad' WHERE state='done'",
                "missing_range": "DELETE FROM ranges WHERE rowid=(SELECT rowid FROM ranges WHERE state='done' LIMIT 1)",
                "root": "UPDATE roots SET body='{}'",
                "layer": "UPDATE layers SET hash='bad'",
                "depth": "UPDATE nodes SET depth=0 WHERE layer LIKE '%/1'",
                "expanded": "UPDATE nodes SET expanded=0 WHERE depth=0",
            }[target]
        )
    with pytest.raises(ValueError):
        await harvest_related(request(source, depth=1), out)


async def test_budget_and_source_contract_changes(related_site, tmp_path):
    source = await seed(related_site, tmp_path / "source")
    out = tmp_path / "graph"
    first = await harvest_related(request(source, depth=1, max_requests=5), out)
    assert not first["accepted"] and first["requests_this_run"] <= 5
    assert (await harvest_related(request(source, depth=1), out))["accepted"]
    with pytest.raises(ValueError, match="changed"):
        await harvest_related(request(source, depth=2), out)
    other = tmp_path / "other"
    first = await harvest_related(request(source, max_requests=5), other)
    related_site[1]["marker"] += 1
    result = await harvest_related(request(source), other)
    assert not result["accepted"] and "metadata_changed" in result["reason"]


async def test_empty_seed_and_lock(related_site, tmp_path):
    source = await seed(related_site, tmp_path / "source", empty=True)
    with FileLock(source / "job.lock"):
        assert (await harvest_related(request(source), tmp_path / "graph"))["status"] == "busy"
    result = await harvest_related(request(source), tmp_path / "graph")
    assert result["accepted"] and result["nodes"] == result["edges"] == 0


async def test_oversized_response_splits_to_recover(related_site, tmp_path):
    related_site[1]["extra_text"] = "x" * 1800
    source = await seed(related_site, tmp_path / "source")
    result = await harvest_related(
        request(source, depth=1, max_response_bytes=6000, max_requests=1000), tmp_path / "graph"
    )
    assert result["accepted"] and result["edges"] == 148, result


async def test_rollback_after_page_write_preserves_frontier(related_site, tmp_path, monkeypatch):
    source = await seed(related_site, tmp_path / "source")
    out = tmp_path / "graph"
    from magic_scraper import related as module

    original = module.range_hash

    def fail(*args):
        raise RuntimeError("injected before range commit")

    with monkeypatch.context() as scoped:
        scoped.setattr(module, "range_hash", fail)
        with pytest.raises(RuntimeError, match="injected"):
            await harvest_related(request(source, depth=1), out)
    with sqlite3.connect(out / "relations.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM edges").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM nodes").fetchone()[0] == 3
    assert module.range_hash is original
    assert (await harvest_related(request(source, depth=1), out))["accepted"]


async def test_declared_relationship_api_is_discovered(related_site):
    report = await discover(
        DiscoveryRequest(url=related_site[0], allow_private=True, delay=0, max_pages=3, max_requests=15)
    )
    assert any("queryRelatedRecords" in op["url"] for op in report["api_catalog"])


@pytest.mark.parametrize(
    "limit,value",
    [
        ("max_nodes", 10),
        ("max_edges", 10),
        ("max_ranges", 3),
        ("max_layers", 1),
        ("max_relations_per_layer", 1),
        ("max_output_bytes", 1000),
        ("max_record_bytes", 240),
    ],
)
async def test_storage_bounds_preserve_resumable_ranges(related_site, tmp_path, limit, value):
    source = await seed(related_site, tmp_path / "source")
    out = tmp_path / "graph"
    first = await harvest_related(request(source, depth=1, **{limit: value}), out)
    assert not first["accepted"] and first["status"] == "partial", first
    final = await harvest_related(request(source, depth=1), out)
    assert final["accepted"] and final["edges"] == 148
    assert final["depth_boundary_nodes"] == 75


async def test_managed_reconciliation_checks_graph_and_records(related_site, tmp_path):
    source = await seed(related_site, tmp_path / "source")
    out = tmp_path / "graph"
    await harvest_related(request(source, depth=1, max_nodes_per_run=1), out)
    spec = ReconcileRequest(reference={"path": str(out)}, candidate={"path": str(out)})
    assert not reconcile(spec, tmp_path / "partial")["accepted"]
    assert (await harvest_related(request(source, depth=1), out))["accepted"]
    assert reconcile(spec, tmp_path / "complete")["accepted"]
    with sqlite3.connect(out / "relations.sqlite3") as db:
        db.execute("DELETE FROM edges WHERE rowid=(SELECT rowid FROM edges LIMIT 1)")
    result = reconcile(spec, tmp_path / "damaged")
    assert not result["accepted"] and "seal" in result["reason"], result


async def test_profile_repair_and_rate_limit_do_not_repeat_blocked_calls(related_site, tmp_path):
    source = await seed(related_site, tmp_path / "source")
    profiles = tmp_path / "profiles"
    lease = ProfileLease("related", profiles, create=True)
    lease.data = {
        "schema_version": 1,
        "id": "related-fixture",
        "revision": 0,
        "origins": [origin(related_site[0])],
        "expires_at": time.time() + 3600,
        "storage": {"cookies": [], "origins": []},
        "headers": {},
    }
    lease.dirty = True
    lease.save()
    lease.close()
    req = request(source, depth=1, access_profile="related", profiles_dir=str(profiles))
    related_site[1]["mode"] = "auth"
    out = tmp_path / "graph"
    first = await harvest_related(req, out)
    assert not first["accepted"] and "authentication" in first["reason"], first
    before = len(related_site[1]["calls"])
    assert not (await harvest_related(req, out))["accepted"]
    assert all(not path.endswith("queryRelatedRecords") for path, _, _ in related_site[1]["calls"][before:])
    lease = ProfileLease("related", profiles)
    lease.observe_headers(related_site[0], {"Authorization": "Bearer fixture-related"})
    lease.save()
    lease.close()
    final = await harvest_related(req, out)
    assert final["accepted"] and "fixture-related" not in json.dumps(final), final
    related_site[1]["mode"] = "rate"
    limited = tmp_path / "limited"
    first = await harvest_related(request(source, depth=1), limited)
    assert not first["accepted"], first
    before = len(related_site[1]["calls"])
    assert not (await harvest_related(request(source, depth=1), limited))["accepted"]
    assert len(related_site[1]["calls"]) == before


async def test_mapserver_and_seed_corruption(related_site, tmp_path):
    mapped = (related_site[0].replace("FeatureServer", "MapServer"), *related_site[1:])
    source = await seed(mapped, tmp_path / "source")
    assert (await harvest_related(request(source, depth=1), tmp_path / "graph"))["accepted"]
    with sqlite3.connect(source / "job.sqlite3") as db:
        db.execute("DELETE FROM arcgis_ids WHERE phase='verify' AND oid=7")
    with pytest.raises(ValueError, match="inventories"):
        await harvest_related(request(source), tmp_path / "other")


async def test_killed_cli_resumes_committed_frontier(related_site, tmp_path):
    source = await seed(related_site, tmp_path / "source")
    out, spec = tmp_path / "graph", tmp_path / "spec.json"
    req = request(source, depth=1)
    req.delay = 0.03
    spec.write_text(req.model_dump_json())
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "from magic_scraper.cli import main; main()",
        "harvest-related",
        "--spec",
        str(spec),
        "--out",
        str(out),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        for _ in range(1500):
            if (out / "relations.sqlite3").exists():
                try:
                    with sqlite3.connect(out / "relations.sqlite3") as db:
                        if db.execute("SELECT count(*) FROM edges").fetchone()[0]:
                            proc.kill()
                            break
                except sqlite3.OperationalError:
                    pass
            if proc.returncode is not None:
                pytest.fail("CLI exited before interruption")
            await asyncio.sleep(0.01)
        else:
            pytest.fail("No committed related range")
        await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.communicate()
    final = await harvest_related(request(source, depth=1), out)
    assert final["accepted"] and final["edges"] == 148
