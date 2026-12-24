"""Native derived reads keep source credentials, selection and checkpoint identity."""

import json
from urllib.parse import urlencode

import httpx
import pytest

from magic_scraper.arcgis import ArcGISCollector
from magic_scraper.harvest import HarvestRequest, harvest
from magic_scraper.session_probe import SessionProbe
from magic_scraper.sessions import ProfileLease, PrepareSessionRequest, prepare_session
from magic_scraper.socrata import SocrataCollector

import test_arcgis as arcgis_fixtures
import test_socrata as socrata_fixtures
from test_arcgis import output_ids
from test_socrata import TOKEN, DATASET, ids
from test_operation_sessions import new_profile, BASE, PRIVATE

arcgis_site = arcgis_fixtures.arcgis_site
soda_site = socrata_fixtures.soda_site


def options(root):
    return dict(
        access_profile="fixture",
        profiles_dir=str(root / "profiles"),
        allow_private=True,
        delay=0,
        max_seconds=60,
    )


@pytest.mark.parametrize("explicit", [True, False])
async def test_arcgis_two_layer_credentials_and_completed_reuse(arcgis_site, tmp_path, explicit):
    base, state = arcgis_site
    state["auth"] = {"0": PRIVATE + "-a", "1": PRIVATE + "-b"}
    p = new_profile(tmp_path, base=base.split("/arcgis/")[0])
    sources, bindings = {}, {}
    for layer, token in state["auth"].items():
        sources[layer] = base + f"/{layer}/query?" + urlencode({"where": "category='even'"})
        bindings[layer] = p.observe_headers(sources[layer], {"Authorization": token})
    p.close()
    for layer in state["auth"]:
        recipe = dict(url=sources[layer], access_binding=bindings[layer] if explicit else "")
        req = HarvestRequest(recipe=recipe, **options(tmp_path))
        directory = tmp_path / layer
        partial = await harvest(req.model_copy(update={"max_pages": 1}), directory)
        assert partial["status"] == "partial" and partial["records"] > 0, partial
        result = await harvest(req, directory)
        assert result["status"] == "complete", result
        assert output_ids(directory) == [n for n in state["ids"] if n % 2 == 0]
        phases = result["metrics"]["native_access"]["phase_requests"]
        assert set(phases) == {"metadata", "count", "inventory", "features"}
        assert sum(phases.values()) == result["metrics"]["requests"] - 1  # public robots
        assert PRIVATE not in json.dumps(result)
        before = (directory / "records.jsonl").read_bytes()
        calls = len(state["calls"])
        reused = await harvest(req, directory)
        assert reused["metrics"]["requests"] == 0 and len(state["calls"]) == calls
        assert (directory / "records.jsonl").read_bytes() == before
    for path, token in state["auth_hits"]:
        if path == "/robots.txt":
            assert token is None
        else:
            assert token == state["auth"][path.split("/FeatureServer/")[1].split("/")[0]]


@pytest.mark.parametrize("protocol", ["2", "3"])
async def test_socrata_scoped_keyset_queries_keep_predicate(soda_site, tmp_path, protocol):
    base, state = soda_site
    state["strict_auth"] = True
    if protocol == "2":
        source = base + f"/resource/{DATASET}.json?" + urlencode({"$where": "category = 'even'"})
        method, body = "GET", None
    else:
        source = base + f"/api/v3/views/{DATASET}/query.json"
        method, body = "POST", {"query": "SELECT * WHERE category = 'even'"}
    p = new_profile(tmp_path, base=base)
    binding = p.observe_headers(source, {"X-App-Token": TOKEN}, method, body)
    p.observe_headers(base + "/resource/zzzz-9999.json", {"X-App-Token": "different"})
    p.close()
    req = HarvestRequest(
        recipe=dict(
            url=source, method=method, json_body=body, read_only=method == "POST", access_binding=binding
        ),
        **options(tmp_path),
    )
    directory = tmp_path / "job"
    first = await harvest(req.model_copy(update={"max_pages": 2}), directory)
    assert first["status"] == "partial" and first["records"] == 74, first
    final = await harvest(req, directory)
    assert final["status"] == "complete", final
    assert ids(directory) == [f"row-{n:06}" for n in range(0, 2507, 2)]
    assert set(final["metrics"]["native_access"]["phase_requests"]) == {"metadata", "count", "rows", "verify"}
    for path, token in state["auth_hits"]:
        assert token == (None if path == "/robots.txt" else TOKEN)
    calls = len(state["calls"])
    assert (await harvest(req, directory))["metrics"]["requests"] == 0
    assert len(state["calls"]) == calls


@pytest.mark.parametrize("adapter", ["arcgis", "socrata"])
async def test_forged_request_or_foreign_dataset_never_reaches_network(tmp_path, adapter):
    source = BASE + (
        "/FeatureServer/0/query?where=name%3D%27a%27"
        if adapter == "arcgis"
        else "/api/v3/views/abcd-1234/query.json"
    )
    method, body = ("GET", None) if adapter == "arcgis" else ("POST", {"query": "SELECT * WHERE name = 'a'"})
    p = new_profile(tmp_path)
    binding = p.observe_headers(source, {"Authorization": PRIVATE}, method, body)
    p.close()
    seen = []

    def response(req):
        seen.append(str(req.url))
        assert req.headers["Authorization"] == PRIVATE
        return httpx.Response(302, headers={"location": "/foreign"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        req = HarvestRequest(
            recipe=dict(
                url=source, method=method, json_body=body, read_only=method == "POST", access_binding=binding
            ),
            **options(tmp_path),
        )
        cls = ArcGISCollector if adapter == "arcgis" else SocrataCollector
        worker = cls(req, tmp_path / "job", client=client)
        try:
            worker.configure_access()
            url, query = (
                (worker.query(returnCountOnly="true"), None)
                if adapter == "arcgis"
                else worker.query(phase="count")
            )
            with pytest.raises(ValueError, match="not generated"):
                await worker.transport.request(
                    method,
                    url + "&changed=yes" if "?" in url else url + "?changed=yes",
                    json_body=query,
                    read_only=True,
                )
            if query is not None:
                with pytest.raises(ValueError, match="not generated"):
                    await worker.transport.request(
                        method, url, json_body={**query, "query": "SELECT *"}, read_only=True
                    )
            with pytest.raises(ValueError, match="outside"):
                worker.transport.native.register(BASE + "/foreign", phase="rows")
            with pytest.raises(ValueError, match="outside"):
                worker.transport.native.register(
                    "https://foreign.test" + url.split(BASE)[1], method, query, phase="rows"
                )
            assert seen == [] and worker.transport.requests == 0
            actual = await worker.transport.request(method, url, json_body=query, read_only=True)
            assert actual.state == "native_redirect_requires_new_contract"
            assert seen == [url]
        finally:
            await worker.transport.close()


async def test_invalid_native_binding_releases_profile_before_job(tmp_path):
    source = BASE + "/FeatureServer/0"
    p = new_profile(tmp_path)
    other = p.observe_headers(BASE + "/FeatureServer/1", {"Authorization": PRIVATE})
    p.close()
    req = HarvestRequest(recipe=dict(url=source, access_binding=other), **options(tmp_path))
    for _ in range(2):
        with pytest.raises(ValueError, match="differs"):
            await harvest(req, tmp_path / "job")
        p = ProfileLease("fixture", tmp_path / "profiles")
        p.close()
    assert not (tmp_path / "job").exists()


async def test_scoped_checkpoint_rejects_losing_native_contract(arcgis_site, tmp_path):
    base, state = arcgis_site
    source = base + "/0"
    p = new_profile(tmp_path, base=base.split("/arcgis/")[0])
    p.observe_headers(source, {})
    p.close()
    req = HarvestRequest(recipe={"url": source}, **options(tmp_path))
    directory = tmp_path / "job"
    partial = await harvest(req.model_copy(update={"max_pages": 1}), directory)
    assert partial["status"] == "partial"
    before = (directory / "records.jsonl").read_bytes()
    p = ProfileLease("fixture", tmp_path / "profiles")
    p.data["access_bindings"] = {}
    p.dirty = True
    p.close()
    calls = len(state["calls"])
    with pytest.raises(ValueError, match="Native access contract changed"):
        await harvest(req, directory)
    assert len(state["calls"]) == calls and (directory / "records.jsonl").read_bytes() == before


def preparation(base, root, source, **probe_options):
    return PrepareSessionRequest(
        url=base + "/prepare",
        ready_selector="#ready",
        browser="chromium",
        respect_robots=False,
        **options(root),
        probes=[
            dict(
                url=source,
                response_kind="object",
                required_fields=["/fields"],
                expected_values={"/objectIdField": "OID"},
                expected_types={"/fields": "array", "/maxRecordCount": "integer"},
                **probe_options,
            )
        ],
    )


@pytest.mark.parametrize("code", [498, 499])
async def test_native_expiry_verified_repair_preserves_exact_checkpoint(arcgis_site, tmp_path, code):
    base, state = arcgis_site
    origin = base.split("/arcgis/")[0]
    source = base + "/0"
    state.update(
        auth={"0": PRIVATE, "1": PRIVATE + "other"}, prepare_source=source, auth_code=code, feature_cap=200
    )
    prep = preparation(origin, tmp_path, source)
    prepared = await prepare_session(prep)
    assert prepared["http_access_verified"]
    assert prepared["probes"][0]["objects"] == 1
    state["expire_after"] = 1
    req = HarvestRequest(
        recipe=dict(url=source, access_binding=prepared["probes"][0]["access_binding"]),
        respect_robots=False,
        session_repair=prep,
        **options(tmp_path),
    )
    before = len(state["calls"])
    result = await harvest(req, tmp_path / "job")
    assert result["status"] == "complete", result
    assert len(result["session_repairs"]) == 1 and result["session_repairs"][0]["status"] == "verified"
    assert output_ids(tmp_path / "job") == state["ids"]
    assert result["resume_anchor_checks"] == 1
    assert result["metrics"]["requests"] == len(state["calls"]) - before
    phases = result["metrics"]["native_access"]["phase_requests"]
    assert sum(phases.values()) + result["session_repairs"][0]["requests"] == result["metrics"]["requests"]
    assert PRIVATE not in json.dumps(result)
    assert (await harvest(req, tmp_path / "job"))["metrics"]["requests"] == 0


async def test_object_probe_failure_preserves_saved_profile(arcgis_site, tmp_path):
    base, state = arcgis_site
    source = base + "/0"
    state.update(auth={"0": PRIVATE, "1": PRIVATE + "other"}, prepare_source=source)
    prep = preparation(base.split("/arcgis/")[0], tmp_path, source)
    await prepare_session(prep)
    path = tmp_path / "profiles/fixture.json"
    original = path.read_bytes()
    bad_probe = prep.probes[0].model_copy(update={"expected_types": {"/objectIdField": "integer"}})
    with pytest.raises(ValueError, match="expected type"):
        await prepare_session(prep.model_copy(update={"probes": [bad_probe]}))
    assert path.read_bytes() == original


@pytest.mark.parametrize("payload", [{"count": True}, {"count": "1"}, {"wrong": 1}, [{"count": 1}]])
def test_object_probe_rejects_wrong_shape_and_types(payload):
    probe = SessionProbe(url=BASE, response_kind="object", expected_types={"/count": "integer"})
    with pytest.raises(ValueError):
        probe.check_response(payload)
    assert probe.check_response({"count": 0}) == {"response_kind": "object", "objects": 1}


def test_object_contract_required_and_old_probe_identity_preserved():
    with pytest.raises(ValueError, match="need a field"):
        SessionProbe(url=BASE, response_kind="object")
    with pytest.raises(ValueError, match="count"):
        SessionProbe(url=BASE, response_kind="object", min_records=0, required_fields=["/id"])
    assert "response_kind" not in SessionProbe(url=BASE).model_dump()
    assert "expected_types" not in SessionProbe(url=BASE).model_dump()


async def test_soda3_http_expiry_renews_original_body_and_resumes(soda_site, tmp_path):
    from magic_scraper.request_templates import save_request

    base, state = soda_site
    state["strict_auth"] = True
    source = base + f"/api/v3/views/{DATASET}/query.json"
    body = {
        "query": "SELECT * WHERE category = 'even' ORDER BY amount DESC LIMIT 37 OFFSET 37",
        "page": {"pageNumber": 2, "pageSize": 37},
        "parameters": {"region": "north"},
    }
    templates = tmp_path / "templates"
    ref = save_request(source, "POST", body, templates)
    prep = PrepareSessionRequest(
        url=base + "/prepare",
        ready_selector="#ready",
        browser="chromium",
        respect_robots=False,
        requests_dir=str(templates),
        **options(tmp_path),
        probes=[
            dict(
                url=source,
                method="POST",
                request_ref=ref,
                allow_read_post=True,
                required_fields=["/name", "/category"],
            )
        ],
    )
    prepared = await prepare_session(prep)
    state["expire_after_rows"] = state["row_calls"] + 1
    req = HarvestRequest(
        recipe=dict(
            url=source,
            method="POST",
            request_ref=ref,
            read_only=True,
            access_binding=prepared["probes"][0]["access_binding"],
        ),
        requests_dir=str(templates),
        respect_robots=False,
        session_repair=prep,
        **options(tmp_path),
    )
    calls = len(state["calls"])
    result = await harvest(req, tmp_path / "job")
    assert result["status"] == "complete", result
    assert len(result["session_repairs"]) == 1 and result["session_repairs"][0]["status"] == "verified"
    assert result["resume_anchor_checks"] == 1
    assert ids(tmp_path / "job") == [f"row-{n:06}" for n in range(0, 2507, 2)]
    assert result["metrics"]["requests"] == len(state["calls"]) - calls
    assert TOKEN not in json.dumps(result)


@pytest.mark.parametrize("status", [498, 499])
async def test_arcgis_http_auth_status_stops_and_gates_derived_reads(tmp_path, status):
    source = BASE + "/FeatureServer/0"
    p = new_profile(tmp_path)
    binding = p.observe_headers(source, {"Authorization": PRIVATE})
    p.close()
    hits = []

    def response(req):
        hits.append(str(req.url))
        return httpx.Response(status, text="expired")

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        req = HarvestRequest(
            recipe=dict(url=source, access_binding=binding), respect_robots=False, **options(tmp_path)
        )
        first = await harvest(req, tmp_path / "job", client=client)
        assert first["status"] == "partial" and first["reason"] == "fetch:authentication_required"
        assert len(hits) == 1
        again = await harvest(req, tmp_path / "job", client=client)
        assert again["metrics"]["requests"] == 0 and len(hits) == 1


async def test_native_request_budget_is_shared_with_robots_and_resume(arcgis_site, tmp_path):
    base, state = arcgis_site
    source = base + "/0"
    p = new_profile(tmp_path, base=base.split("/arcgis/")[0])
    p.observe_headers(source, {})
    p.close()
    req = HarvestRequest(recipe=dict(url=source), **options(tmp_path))
    first = await harvest(req.model_copy(update={"max_requests": 2}), tmp_path / "job")
    assert first["status"] == "partial" and first["metrics"]["requests"] == 2
    assert len(state["calls"]) == 2
    final = await harvest(req, tmp_path / "job")
    assert final["status"] == "complete" and output_ids(tmp_path / "job") == state["ids"]
