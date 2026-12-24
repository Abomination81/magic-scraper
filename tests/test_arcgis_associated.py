"""Authenticated associated resources against a real capped, cyclic ArcGIS fixture."""

import hashlib
import http.client
import io
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from magic_scraper.attachments import AttachmentRequest, harvest_attachments
from magic_scraper.harvest import HarvestRequest, harvest
from magic_scraper.related import RelatedRequest, harvest_related
from magic_scraper.request_templates import save_request
from magic_scraper.sessions import PrepareSessionRequest, ProfileLease, prepare_session
from magic_scraper.urls import origin

import test_related as fixtures
from test_file_batch import rows
from test_native_access import options
from test_operation_sessions import new_profile, PRIVATE

related_site = fixtures.related_site
PARAMS = {"f": "json", "objectIds": "7,13", "outFields": "*"}


@pytest.fixture
def associated_site(related_site):
    upstream, graph, feature = related_site
    graph["size"] = 11
    state = dict(
        calls=[],
        token=PRIVATE,
        mode="form",
        auth_code=498,
        auth_status=200,
        attachment_reads=0,
        related_reads=0,
        files={1: bytes(range(256)) * 1536, 2: b""},
    )
    address = urlsplit(upstream)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            self.serve()

        def do_GET(self):
            self.serve()

        def serve(self):
            parsed = urlsplit(self.path)
            body = (
                dict(
                    (k, v[0])
                    for k, v in parse_qs(
                        self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
                    ).items()
                )
                if self.command == "POST"
                else {}
            )
            query = dict((k, v[0]) for k, v in parse_qs(parsed.query).items())
            state["calls"].append(
                dict(
                    method=self.command, path=parsed.path, query=query, body=body, headers=dict(self.headers)
                )
            )
            status, kind, headers = 200, "application/json", {}
            if parsed.path == "/robots.txt":
                data, kind = b"User-agent: *\nDisallow:\n", "text/plain"
            elif parsed.path in {"/", "/prepare"}:
                source = state["source"]
                token = "wrong" if state.get("bad_preparation") else state["token"]
                if state["mode"] == "form":
                    args = json.dumps(
                        dict(
                            method="POST",
                            headers={"Content-Type": "application/x-www-form-urlencoded"},
                            body=urlencode({**PARAMS, "token": token}),
                        )
                    )
                elif state["mode"] == "query":
                    source += "&" + urlencode({"token": token})
                    args = "{}"
                else:
                    args = json.dumps(dict(headers={"X-Esri-Authorization": "Bearer " + token}))
                data = f'<html><body><div id="ready" hidden>Ready</div><script>fetch({json.dumps(source)},{args}).then(r=>r.json()).then(()=>document.querySelector("#ready").hidden=false)</script></body></html>'.encode()
                kind = "text/html"
            else:
                associated = "/attachments" in parsed.path or parsed.path.endswith(
                    ("/queryRelatedRecords", "/queryAttachments")
                )
                if associated:
                    key = (
                        "attachment_reads"
                        if "/attachments" in parsed.path or parsed.path.endswith("/queryAttachments")
                        else "related_reads"
                    )
                    state[key] += 1
                    if state.get("expire_on") == key and state[key] >= state.get("expire_at", 1):
                        state["token"] += "-renewed"
                        state["expire_on"] = None
                credential = (
                    self.headers.get("X-Esri-Authorization", "").removeprefix("Bearer ")
                    or body.get("token")
                    or query.get("token")
                )
                if (
                    credential != state["token"]
                    or state.get("fail_files")
                    and re.search(r"/attachments/\d+$", parsed.path)
                ):
                    status = state["auth_status"]
                    data = {"error": {"code": state["auth_code"], "message": "Token required"}}
                elif parsed.path.endswith("/queryAttachments") and state.get("bulk"):
                    layer = int(parsed.path.split("/FeatureServer/")[1].split("/")[0])
                    parents = [int(p) for p in query["objectIds"].split(",")]
                    mode = state.get("bulk_fault")
                    selected = []
                    for oid in parents:
                        files = (
                            state["files"]
                            if layer == 0 and oid == 7
                            else state.get("graph_files", {}).get((layer, oid), {})
                        )
                        for aid, raw in files.items():
                            info = dict(
                                id=aid,
                                name=f"file-{aid}",
                                contentType="application/octet-stream",
                                size=len(raw),
                            )
                            if state.get("bulk_extra_text"):
                                info["notes"] = state["bulk_extra_text"]
                            if state.get("bulk_return_url"):
                                info["url"] = f"http://{self.headers['Host']}/untrusted?token={credential}"
                            if state.get("bulk_aliases"):
                                for k, alias in {
                                    "id": "ATTACHMENTID",
                                    "name": "ATT_NAME",
                                    "contentType": "CONTENT_TYPE",
                                    "size": "DATA_SIZE",
                                }.items():
                                    info[alias] = info[k]
                                    if state.get("bulk_aliases") == "only":
                                        del info[k]
                            if mode == "alias_conflict":
                                info["DATA_SIZE"] = len(raw) + 1
                            selected.append((oid, info))
                    if query.get("returnCountOnly") == "true":
                        state["bulk_counts"] = state.get("bulk_counts", 0) + 1
                        if mode == "changed_verify" and state["bulk_counts"] >= 2:
                            for _, info in selected:
                                info["name"] += "-changed"
                        data = {
                            "attachmentGroups": [
                                dict(parentObjectId=oid, count=sum(p == oid for p, _ in selected))
                                for oid in parents
                                if any(p == oid for p, _ in selected)
                            ]
                        }
                        if mode == "omitted_parent" and data["attachmentGroups"]:
                            data["attachmentGroups"].pop()
                        if mode == "low_count":
                            for group in data["attachmentGroups"]:
                                group["count"] = max(1, group["count"] - 1)
                    else:
                        offset = int(query["resultOffset"])
                        if mode == "changed_verify" and state.get("bulk_counts", 0) >= 2:
                            for _, info in selected:
                                info["name"] += "-changed"
                        count = min(int(query["resultRecordCount"]), state.get("bulk_cap", graph["cap"]))
                        page = selected[offset : offset + count]
                        if mode == "duplicate" and offset and page:
                            page[0] = selected[0]
                        if mode == "foreign_parent" and page:
                            page[0] = (999, page[0][1])
                        if mode == "no_progress" and offset < len(selected):
                            page = []
                        groups = {}
                        for oid, info in page:
                            groups.setdefault(oid, []).append(info)
                        data = {
                            "attachmentGroups": [
                                dict(parentObjectId=oid, attachmentInfos=infos)
                                for oid, infos in groups.items()
                            ]
                        }
                        if mode == "terminal_flag":
                            data["exceededTransferLimit"] = False
                        elif not state.get("bulk_silent", False):
                            data["exceededTransferLimit"] = offset + len(page) < len(selected)
                        state.setdefault("bulk_offsets", []).append(offset)
                elif re.search(r"/\d+/attachments$", parsed.path):
                    oid = int(parsed.path.split("/")[-2])
                    layer = int(parsed.path.split("/FeatureServer/")[1].split("/")[0])
                    files = (
                        state["files"]
                        if layer == 0 and oid == 7
                        else state.get("graph_files", {}).get((layer, oid), {})
                    )
                    data = {
                        "attachmentInfos": [
                            dict(
                                id=aid,
                                name=f"file-{aid}",
                                contentType="application/octet-stream",
                                size=len(raw),
                            )
                            for aid, raw in files.items()
                        ]
                    }
                elif re.search(r"/attachments/\d+$", parsed.path):
                    aid = int(parsed.path.rsplit("/", 1)[-1])
                    layer, oid = map(int, parsed.path.split("/FeatureServer/")[1].split("/")[:2])
                    files = (
                        state["files"]
                        if layer == 0 and oid == 7
                        else state.get("graph_files", {}).get((layer, oid), {})
                    )
                    raw = files[aid]
                    start = int(self.headers.get("Range", "bytes=0-").split("=")[1].split("-")[0])
                    data, kind = raw[start:], "application/octet-stream"
                    headers["ETag"] = '"' + hashlib.sha256(raw).hexdigest() + '"'
                    if self.headers.get("Range"):
                        status = 206 if start < len(raw) else 416
                        headers["Content-Range"] = (
                            f"bytes {start}-{len(raw) - 1}/{len(raw)}"
                            if status == 206
                            else f"bytes */{len(raw)}"
                        )
                else:
                    params = {k: v for k, v in {**query, **body}.items() if k.lower() != "token"}
                    connection = http.client.HTTPConnection(address.hostname, address.port)
                    try:
                        connection.request("GET", parsed.path + "?" + urlencode(params))
                        response = connection.getresponse()
                        data = json.loads(response.read())
                    finally:
                        connection.close()
                    if parsed.path.endswith("/FeatureServer/0"):
                        data["hasAttachments"] = True
                    elif "graph_files" in state and re.search(r"/FeatureServer/\d+$", parsed.path):
                        layer = int(parsed.path.rsplit("/", 1)[-1])
                        data["hasAttachments"] = any(key[0] == layer for key in state["graph_files"])
                    if state.get("bulk") and re.search(r"/FeatureServer/\d+$", parsed.path):
                        data["advancedQueryCapabilities"].update(
                            supportsQueryAttachments=True,
                            supportsQueryAttachmentsCountOnly=state.get("bulk_count_support", True),
                            supportsPagination=True,
                        )
                        if state.get("bulk_aliases") or state.get("bulk_fault") == "alias_conflict":
                            data["attachmentProperties"] = [
                                dict(name=k, fieldName=v, isEnabled=True)
                                for k, v in {
                                    "id": "ATTACHMENTID",
                                    "name": "ATT_NAME",
                                    "contentType": "CONTENT_TYPE",
                                    "size": "DATA_SIZE",
                                }.items()
                            ]
            raw = data if isinstance(data, bytes) else json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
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
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        yield base, state, graph
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def setup(root, base, state, mode):
    state["mode"] = mode
    source = base + "/FeatureServer/0/query"
    if mode != "form":
        source += "?" + urlencode(PARAMS)
    state["source"] = source
    p = new_profile(root, base=base)
    if mode == "form":
        binding = p.observe_headers(
            source,
            {"Content-Type": "application/x-www-form-urlencoded"},
            "POST",
            urlencode({**PARAMS, "token": PRIVATE}),
        )
    elif mode == "query":
        binding = p.observe_headers(source + "&token=" + PRIVATE, {})
    else:
        binding = p.observe_headers(source, {"X-Esri-Authorization": "Bearer " + PRIVATE})
    p.close()
    recipe = dict(url=source, access_binding=binding)
    if mode == "form":
        recipe.update(method="POST", form_body=PARAMS)
    return recipe


def preparation(root, base, state):
    form = state["mode"] == "form"
    ref = (
        save_request(state["source"], "POST", PARAMS, root / "requests", body_encoding="form") if form else ""
    )
    return PrepareSessionRequest(
        url=base + "/prepare",
        browser="chromium",
        ready_selector="#ready",
        requests_dir=str(root / "requests"),
        probes=[
            dict(
                url=state["source"],
                method="POST" if form else "GET",
                request_ref=ref,
                row_path="/features",
                required_fields=["/attributes/OID"],
            )
        ],
        **options(root),
    )


async def seed(root, base, state, mode):
    recipe = setup(root, base, state, mode)
    source = root / "source"
    result = await harvest(HarvestRequest(recipe=recipe, **options(root)), source)
    assert result["status"] == "complete" and result["records"] == 2, result
    return source


@pytest.mark.parametrize("mode", ["form", "query", "header"])
@pytest.mark.parametrize("kind", ["attachments", "related"])
async def test_scoped_associated_reads_and_zero_request_reuse(associated_site, tmp_path, mode, kind):
    base, state, graph = associated_site
    source = await seed(tmp_path, base, state, mode)
    cls, call = (
        (AttachmentRequest, harvest_attachments)
        if kind == "attachments"
        else (RelatedRequest, harvest_related)
    )
    request = cls(source_dir=str(source), **options(tmp_path))
    before = len(state["calls"])
    result = await call(request, tmp_path / kind)
    assert result["accepted"], result
    assert result["requests_this_run"] == len(state["calls"]) - before
    if kind == "attachments":
        assert result["features"] == 2 and result["files"] == 2
        for row in rows(Path(result["batch"]["artifacts"]["files"]["path"])):
            assert (
                Path(row["file"]).read_bytes() == state["files"][row["item"]["provenance"]["attachment_id"]]
            )
        assert not any(
            "/13/attachments/" in c["path"] or "/31/attachments" in c["path"] for c in state["calls"]
        )
    else:
        assert result["edges"] == 46, result  # 22 children + 2 tags + 22 cyclic parent edges.
    for wire in state["calls"][before:]:
        assert "token" not in wire["query"] and not wire["body"]
        if wire["path"] == "/robots.txt":
            assert not wire["headers"].get("x-esri-authorization")
        else:
            assert {k.lower(): v for k, v in wire["headers"].items()}[
                "x-esri-authorization"
            ] == "Bearer " + PRIVATE
    before = len(state["calls"])
    assert (await call(request, tmp_path / kind))["requests_this_run"] == 0
    assert len(state["calls"]) == before
    for path in (tmp_path / kind).rglob("*"):
        if path.is_file():
            assert PRIVATE.encode() not in path.read_bytes(), path


@pytest.mark.parametrize("kind", ["attachments", "related"])
@pytest.mark.parametrize("status", [200, 499])
async def test_verified_repair_keeps_source_and_other_gates(associated_site, tmp_path, kind, status):
    base, state, _ = associated_site
    source = await seed(tmp_path, base, state, "form")
    p = ProfileLease("fixture", tmp_path / "profiles")
    p.data["access"] = {origin(base): {"operations": {"unrelated": {"kind": "authentication_required"}}}}
    p.dirty = True
    p.close()
    state.update(
        expire_on="attachment_reads" if kind == "attachments" else "related_reads",
        expire_at=2,
        auth_status=status,
    )
    cls, call = (
        (AttachmentRequest, harvest_attachments)
        if kind == "attachments"
        else (RelatedRequest, harvest_related)
    )
    request = cls(
        source_dir=str(source), session_repair=preparation(tmp_path, base, state), **options(tmp_path)
    )
    before = len(state["calls"])
    result = await call(request, tmp_path / kind)
    assert result["accepted"], result
    assert [r["status"] for r in result["session_repairs"]] == ["verified"]
    assert result["requests_this_run"] == len(state["calls"]) - before
    assert (
        result["access"]["origin_states"][origin(base)]["operations"]["unrelated"]["kind"]
        == "authentication_required"
    )


async def test_private_query_attachment_mode_and_tampered_descriptor(associated_site, tmp_path):
    from magic_scraper.downloads import DownloadRequest, download

    base, state, _ = associated_site
    source = await seed(tmp_path, base, state, "form")
    request = AttachmentRequest(source_dir=str(source), token_transport="query", **options(tmp_path))
    result = await harvest_attachments(request, tmp_path / "files")
    assert result["accepted"], result
    assert all(w["query"].get("token") == PRIVATE for w in state["calls"] if "/attachments" in w["path"])
    item = rows(tmp_path / "files/manifest.jsonl")[0]
    item["native_read"]["object_id"] = 999
    before = len(state["calls"])
    with pytest.raises(ValueError, match="integrity"):
        await download(
            DownloadRequest(url=item["url"], native_read=item["native_read"], **options(tmp_path)),
            tmp_path / "tampered.bin",
        )
    assert len(state["calls"]) == before


@pytest.mark.parametrize("status", [200, 498])
async def test_attachment_auth_error_preserves_partial_bytes(associated_site, tmp_path, status):
    from magic_scraper.downloads import DownloadRequest, download

    base, state, _ = associated_site
    source = await seed(tmp_path, base, state, "form")
    request = AttachmentRequest(source_dir=str(source), max_total_bytes=100_000, **options(tmp_path))
    partial = await harvest_attachments(request, tmp_path / "files")
    assert not partial["accepted"]
    item = rows(tmp_path / "files/manifest.jsonl")[0]
    path = tmp_path / "files/downloads/files" / (hashlib.sha256(item["url"].encode()).hexdigest() + ".bin")
    # Queue IDs are normalized URL digests; find the actual partial receipt instead of assuming a filename.
    path = next((tmp_path / "files/downloads/files").glob("*.part"))
    before = path.read_bytes()
    assert before and len(before) < len(state["files"][1])
    state.update(fail_files=True, auth_status=status)
    result = await download(
        DownloadRequest(url=item["url"], native_read=item["native_read"], **options(tmp_path)),
        path.with_suffix(""),
    )
    assert result["status"] == "blocked", result
    assert path.read_bytes() == before


async def test_acquisition_schedules_associated_jobs_and_one_extractor_per_queue(associated_site, tmp_path):
    from magic_scraper.acquisition import acquire_site
    from magic_scraper.acquisition_spec import AcquisitionRequest

    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    base, state, _ = associated_site
    setup(tmp_path, base, state, "form")
    buffer = io.BytesIO()
    pq.write_table(pa.table({"value": list(range(31))}), buffer)
    state["files"] = {1: buffer.getvalue(), 2: buffer.getvalue()}
    await prepare_session(preparation(tmp_path, base, state))
    request = AcquisitionRequest(
        discovery=dict(
            url=base,
            requests_dir=str(tmp_path / "requests"),
            max_resources_per_run=10,
            **{k: v for k, v in options(tmp_path).items() if k != "max_seconds"},
        ),
        browser_jobs=[dict(url=base + "/prepare", browser="chromium", max_states=1, max_actions=1)],
        arcgis=dict(depth=2),
        extract_pdf=False,
        max_stages_per_run=30,
        max_seconds=60,
    )
    out = tmp_path / "acquire"
    result = await acquire_site(request, out)
    for _ in range(5):
        if result["pipeline_exhausted"]:
            break
        result = await acquire_site(request, out)
    jobs = rows(out / "jobs.jsonl")
    assert result["pipeline_exhausted"], jobs
    assert len([j for j in jobs if j["kind"] == "attachments"]) == 1, jobs
    assert len([j for j in jobs if j["kind"] == "related"]) == 1, jobs
    extracts = [j for j in jobs if j["kind"] == "parquet"]
    assert len(extracts) == 1 and extracts[0]["result"]["rows"] == 62, extracts
    assert len(rows(out / "native-files.jsonl")) == 2
    before = len(state["calls"])
    reuse = await acquire_site(request, out)
    assert reuse["requests_this_run"] == reuse["stages_this_run"] == 0
    assert len(state["calls"]) == before


@pytest.mark.parametrize("kind", ["attachments", "related"])
async def test_operation_gate_and_one_request_budget_survive_retry(associated_site, tmp_path, kind):
    base, state, _ = associated_site
    source = await seed(tmp_path, base, state, "form")
    state["token"] += "-expired"
    cls, call = (
        (AttachmentRequest, harvest_attachments)
        if kind == "attachments"
        else (RelatedRequest, harvest_related)
    )
    request = cls(source_dir=str(source), max_requests=1, respect_robots=False, **options(tmp_path))
    before = len(state["calls"])
    result = await call(request, tmp_path / kind)
    assert result["requests_this_run"] == len(state["calls"]) - before == 1
    assert result["reason"] == "fetch:authentication_required"
    before = len(state["calls"])
    retry = await call(request.model_copy(update={"retry_failed": True}), tmp_path / kind)
    assert retry["requests_this_run"] == 0 and len(state["calls"]) == before
    assert not retry["accepted"]


@pytest.mark.parametrize("kind", ["attachments", "related"])
async def test_failed_repair_preserves_credentials_and_accounts_requests(associated_site, tmp_path, kind):
    base, state, _ = associated_site
    source = await seed(tmp_path, base, state, "form")
    before_records = (source / "records.jsonl").read_bytes()
    p = ProfileLease("fixture", tmp_path / "profiles")
    material = json.dumps(p.data["access_bindings"], sort_keys=True)
    p.close()
    state.update(token=PRIVATE + "-expired", bad_preparation=True)
    cls, call = (
        (AttachmentRequest, harvest_attachments)
        if kind == "attachments"
        else (RelatedRequest, harvest_related)
    )
    request = cls(
        source_dir=str(source), session_repair=preparation(tmp_path, base, state), **options(tmp_path)
    )
    before = len(state["calls"])
    result = await call(request, tmp_path / kind)
    assert not result["accepted"] and result["session_repairs"][0]["status"] == "failed"
    assert result["requests_this_run"] == len(state["calls"]) - before
    p = ProfileLease("fixture", tmp_path / "profiles")
    assert json.dumps(p.data["access_bindings"], sort_keys=True) == material
    p.close()
    assert (source / "records.jsonl").read_bytes() == before_records


@pytest.mark.parametrize("kind", ["attachments", "related"])
async def test_expired_profile_repaired_before_first_child_request(associated_site, tmp_path, kind):
    base, state, _ = associated_site
    source = await seed(tmp_path, base, state, "form")
    p = ProfileLease("fixture", tmp_path / "profiles")
    p.data["expires_at"] = time.time() - 1
    p.dirty = True
    p.close()
    cls, call = (
        (AttachmentRequest, harvest_attachments)
        if kind == "attachments"
        else (RelatedRequest, harvest_related)
    )
    request = cls(
        source_dir=str(source), session_repair=preparation(tmp_path, base, state), **options(tmp_path)
    )
    before = len(state["calls"])
    result = await call(request, tmp_path / kind)
    assert result["accepted"] and result["session_repairs"][0]["status"] == "verified", result
    assert result["requests_this_run"] == len(state["calls"]) - before


async def test_relationship_checkpoint_restores_only_reachable_layers(associated_site, tmp_path):
    base, state, _ = associated_site
    source = await seed(tmp_path, base, state, "form")
    request = RelatedRequest(source_dir=str(source), max_nodes_per_run=1, **options(tmp_path))
    out = tmp_path / "relations"
    for _ in range(20):
        result = await harvest_related(request, out)
        if result["accepted"]:
            break
    assert result["accepted"] and result["edges"] == 46, result
    assert (
        len({(r["_relation"]["layer"], r["_relation"]["object_id"]) for r in rows(out / "records.jsonl")})
        == 15
    )


async def test_associated_delivery_policy_change_requires_new_generation(associated_site, tmp_path):
    base, state, _ = associated_site
    source = await seed(tmp_path, base, state, "form")
    request = AttachmentRequest(source_dir=str(source), max_features_per_run=1, **options(tmp_path))
    out = tmp_path / "files"
    await harvest_attachments(request, out)
    before = len(state["calls"])
    with pytest.raises(ValueError, match="source or access identity changed"):
        await harvest_attachments(request.model_copy(update={"token_transport": "query"}), out)
    assert len(state["calls"]) == before


async def test_verified_renewal_at_last_file_attempt_resumes_next_invocation(associated_site, tmp_path):
    base, state, _ = associated_site
    source = await seed(tmp_path, base, state, "form")
    state.update(expire_on="attachment_reads", expire_at=3)
    request = AttachmentRequest(
        source_dir=str(source),
        max_files_per_run=1,
        session_repair=preparation(tmp_path, base, state),
        **options(tmp_path),
    )
    out = tmp_path / "files"
    first = await harvest_attachments(request, out)
    assert not first["accepted"] and first["session_repairs"][0]["status"] == "verified", first
    assert first["files_attempted_this_run"] == 1
    result = await harvest_attachments(request, out, initial_access=first["access"]["origin_states"])
    if not result["accepted"]:
        result = await harvest_attachments(request, out, initial_access=result["access"]["origin_states"])
    assert result["accepted"] and not result["session_repairs"], result
