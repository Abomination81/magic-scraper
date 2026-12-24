"""Real HTTP/form/browser evidence for operation-scoped Esri credential formats."""

import json
from urllib.parse import urlencode, urlsplit, parse_qsl

import httpx
import pytest

from magic_scraper.arcgis_credentials import separate, encoding_for
from magic_scraper.browser import ingest_exchange
from magic_scraper.captures import CaptureCompileRequest, compile_capture, canonical_collection
from magic_scraper.credentials import request_context, validate, fingerprint, binding_key
from magic_scraper.discovery import Discovery
from magic_scraper.harvest import HarvestRequest, harvest
from magic_scraper.models import DiscoveryRequest
from magic_scraper.recipes import CollectionRecipe, compile_operation
from magic_scraper.request_templates import save_request, load_request
from magic_scraper.sessions import ProfileLease, PrepareSessionRequest, prepare_session
from magic_scraper.transport import Transport

import test_arcgis as fixtures
from test_arcgis import output_ids
from test_native_access import options
from test_operation_sessions import new_profile, BASE, PRIVATE

arcgis_site = fixtures.arcgis_site
PARAMS = {"where": "category='even'", "outFields": "*", "f": "json"}


def setup(state, base, mode):
    source = base + "/0/query"
    state.update(ids=list(range(1, 102)), auth={"0": PRIVATE}, auth_mode=mode, feature_cap=17)
    if mode != "form":
        source += "?" + urlencode(PARAMS)
    state.update(prepare_source=source, prepare_body=PARAMS)
    return source


def observed(source, mode, token=PRIVATE):
    if mode == "form":
        return (
            source,
            "POST",
            urlencode({**PARAMS, "token": token}),
            {"Content-Type": "application/x-www-form-urlencoded"},
        )
    if mode == "query":
        return source + "&" + urlencode({"token": token}), "GET", None, {}
    return source, "GET", None, {"X-Esri-Authorization": "Bearer " + token}


def preparation(root, base, source, mode):
    method = "POST" if mode == "form" else "GET"
    ref = (
        save_request(source, method, PARAMS, root / "requests", body_encoding="form")
        if mode == "form"
        else ""
    )
    return PrepareSessionRequest(
        url=base + "/prepare",
        browser="chromium",
        ready_selector="#ready",
        respect_robots=False,
        requests_dir=str(root / "requests"),
        **options(root),
        probes=[
            dict(
                url=source,
                method=method,
                request_ref=ref,
                row_path="/features",
                required_fields=["/attributes/OID"],
            )
        ],
    )


@pytest.mark.parametrize("mode", ["query", "form", "esri_header"])
async def test_browser_preparation_expiry_repair_and_exact_reuse(arcgis_site, tmp_path, mode):
    base, state = arcgis_site
    source = setup(state, base, mode)
    origin = base.split("/arcgis/")[0]
    prep = preparation(tmp_path, origin, source, mode)
    verified = await prepare_session(prep)
    assert verified["http_access_verified"]
    binding = verified["probes"][0]["access_binding"]
    recipe = dict(url=source, access_binding=binding, page_size=17)
    if mode == "form":
        recipe.update(method="POST", form_body=PARAMS)
    req = HarvestRequest(recipe=recipe, respect_robots=False, session_repair=prep, **options(tmp_path))
    state["expire_after"] = 1
    before = len(state["calls"])
    result = await harvest(req, tmp_path / "job")
    assert result["status"] == "complete", result
    assert output_ids(tmp_path / "job") == list(range(2, 102, 2))
    assert result["resume_anchor_checks"] == 1
    assert result["session_repairs"][0]["status"] == "verified"
    assert result["session_repairs"][0]["probes"][0]["access_binding"] == binding
    assert result["metrics"]["requests"] == len(state["calls"]) - before
    before = len(state["calls"])
    assert (await harvest(req, tmp_path / "job"))["metrics"]["requests"] == 0
    assert len(state["calls"]) == before
    for path in (tmp_path / "job").rglob("*"):
        if path.is_file():
            assert PRIVATE.encode() not in path.read_bytes(), path
    for method, url, headers, posted in state["wire"]:
        if "/FeatureServer/" not in url:
            assert "token" not in url and not posted.get("token")
            assert "X-Esri-Authorization" not in headers
        elif mode == "form":
            assert method == "POST" and "token" not in url
            assert any(
                k.lower() == "content-type" and v.startswith("application/x-www-form-urlencoded")
                for k, v in headers.items()
            )
            assert posted["token"].startswith(PRIVATE)
        elif mode == "query":
            assert method == "GET" and dict(parse_qsl(urlsplit(url).query))["token"].startswith(PRIVATE)


@pytest.mark.parametrize("mode", ["query", "form", "esri_header"])
async def test_discovered_operation_compiles_without_exporting_credentials(arcgis_site, tmp_path, mode):
    base, state = arcgis_site
    source = setup(state, base, mode)
    p = new_profile(tmp_path, base=base.split("/arcgis/")[0])
    p.close()
    discovery = Discovery(
        DiscoveryRequest(
            url=source,
            requests_dir=str(tmp_path / "requests"),
            respect_robots=False,
            **{k: v for k, v in options(tmp_path).items() if k != "max_seconds"},
        )
    )
    url, method, body, headers = observed(source, mode)
    try:
        op = ingest_exchange(
            discovery,
            url,
            method,
            200,
            json.dumps({"features": [{"attributes": {"OID": 2}}]}),
            request_body=body or "",
            request_headers=headers,
        )
        assert op is not None and PRIVATE not in json.dumps(op.model_dump())
        assert "REDACTED" not in op.url
        if mode == "form":
            capture = next(iter(discovery.captures.values()))
            recipe = compile_capture(
                CaptureCompileRequest(capture=capture, requests_dir=str(tmp_path / "requests"))
            )
            assert recipe.body_encoding == "form"
            normalized = canonical_collection(capture, tmp_path / "requests", tmp_path / "owned")
            assert normalized.body_encoding == "form"
            assert load_request(normalized.request_ref, tmp_path / "owned")["body_encoding"] == "form"
        else:
            recipe = compile_operation(op)
    finally:
        await discovery.transport.close()
    result = await harvest(
        HarvestRequest(
            recipe=recipe, requests_dir=str(tmp_path / "requests"), respect_robots=False, **options(tmp_path)
        ),
        tmp_path / "job",
    )
    assert result["status"] == "complete", result
    assert output_ids(tmp_path / "job") == list(range(2, 102, 2))
    for folder in ("requests", "owned", "job"):
        for path in (tmp_path / folder).rglob("*"):
            if path.is_file():
                assert PRIVATE.encode() not in path.read_bytes(), path


@pytest.mark.parametrize("mode", ["query", "form"])
async def test_rotation_requires_verified_promotion_and_preserves_other_operation(tmp_path, mode):
    source = BASE + "/FeatureServer/0/query" + ("?" + urlencode(PARAMS) if mode == "query" else "")
    p = new_profile(tmp_path)
    url, method, body, headers = observed(source, mode)
    key = p.observe_headers(url, headers, method, body)
    url2, _, body2, _ = observed(source, mode, PRIVATE + "-new")
    with pytest.raises(ValueError, match="prepare and verify"):
        p.observe_headers(url2, headers, method, body2)
    assert p.observe_headers(url2, headers, method, body2, allow_rotation=True) == key
    context = request_context(
        source, method, PARAMS if mode == "form" else None, "form" if mode == "form" else None
    )
    assert PRIVATE not in json.dumps(context)
    assert p.data["access_bindings"][key]["context"] == context
    assert (
        p.operation_key(
            source.replace("/0/", "/1/"),
            method,
            PARAMS if mode == "form" else None,
            "form" if mode == "form" else None,
        )
        != key
    )
    calls = []

    async def reply(req):
        calls.append(req)
        return httpx.Response(200, json={"features": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        t = Transport(
            DiscoveryRequest(url=source, allow_private=True, respect_robots=False, delay=0),
            profile=p,
            client=client,
        )
        try:
            with pytest.raises(ValueError, match="differs"):
                await t.request(
                    method,
                    source.replace("/0/", "/1/"),
                    json_body=PARAMS if mode == "form" else None,
                    body_encoding="form" if mode == "form" else None,
                    read_only=True,
                    access_binding=key,
                )
            assert not calls
        finally:
            await t.close()
    p.close()


@pytest.mark.parametrize(
    "body", ["token=a&TOKEN=b", "where=a&where=b", "token=%ZZ", "token=%FF", {"where": 5}]
)
def test_ambiguous_or_malformed_forms_rejected(body):
    with pytest.raises(ValueError):
        separate(BASE + "/FeatureServer/0/query", "POST", body, "form")


def test_form_json_identity_and_old_template_bytes(tmp_path):
    url = BASE + "/FeatureServer/0/query"
    assert request_context(url, "POST", PARAMS, "form") != request_context(url, "POST", PARAMS, "json")
    assert encoding_for(url, "POST", "where=a", {"Content-Type": "application/json"}) == "json"
    ref = save_request(BASE + "/items", "POST", {"page": 1}, tmp_path)
    assert (
        tmp_path / (ref + ".json")
    ).read_text() == '{"body":{"page":1},"method":"POST","url":"' + BASE + '/items"}'
    assert "body_encoding" not in CollectionRecipe(url=BASE).model_dump()
    assert "form_body" not in CollectionRecipe(url=BASE).model_dump()
    with pytest.raises(ValueError, match="scoped profile"):
        CollectionRecipe(url=url, method="POST", form_body={"token": PRIVATE})
    with pytest.raises(ValueError, match="recognized ArcGIS"):
        CollectionRecipe(url=BASE + "/items", method="POST", form_body=PARAMS)


def test_tampered_parameter_placement_rejected_even_with_recomputed_hash(tmp_path):
    p = new_profile(tmp_path)
    key = p.observe_headers(BASE + "/FeatureServer/0/query?token=" + PRIVATE, {})
    entry = p.data["access_bindings"][key]
    entry["parameters"][0]["name"] = "where"
    entry["integrity_hash"] = fingerprint({k: v for k, v in entry.items() if k != "integrity_hash"})
    with pytest.raises(ValueError, match="integrity"):
        validate(p, key, entry)
    p.dirty = False
    p.close()


async def test_public_form_collection_without_profile(arcgis_site, tmp_path):
    base, state = arcgis_site
    state["ids"] = list(range(1, 10))
    result = await harvest(
        HarvestRequest(
            recipe=dict(url=base + "/0/query", method="POST", form_body=PARAMS),
            allow_private=True,
            respect_robots=False,
            delay=0,
        ),
        tmp_path / "job",
    )
    assert result["status"] == "complete", result
    assert output_ids(tmp_path / "job") == [2, 4, 6, 8]


async def test_large_form_predicate_stays_in_post_body(arcgis_site, tmp_path):
    base, state = arcgis_site
    state["ids"] = [1, 2, 3, 4]
    where = "category='even'" + " AND 1=1" * 1500
    result = await harvest(
        HarvestRequest(
            recipe=dict(url=base + "/0/query", method="POST", form_body={**PARAMS, "where": where}),
            allow_private=True,
            respect_robots=False,
            delay=0,
        ),
        tmp_path / "job",
    )
    assert result["status"] == "complete", result
    assert output_ids(tmp_path / "job") == [2, 4]
    queries = [r for r in state["wire"] if urlsplit(r[1]).path.endswith("/query")]
    assert queries and all(r[0] == "POST" and len(r[1]) < 100 for r in queries)
    assert any(r[3].get("where") == where for r in queries)


@pytest.mark.parametrize("mode", ["query", "form"])
async def test_failed_renewal_retains_profile_and_checkpoint(arcgis_site, tmp_path, mode):
    base, state = arcgis_site
    source = setup(state, base, mode)
    prep = preparation(tmp_path, base.split("/arcgis/")[0], source, mode)
    verified = await prepare_session(prep)
    binding = verified["probes"][0]["access_binding"]
    p = ProfileLease("fixture", tmp_path / "profiles")
    material = json.loads(json.dumps(p.data["access_bindings"]))
    p.close()
    state.update(expire_after=1, bad_renewal=True)
    recipe = dict(url=source, access_binding=binding, page_size=17)
    if mode == "form":
        recipe.update(method="POST", form_body=PARAMS)
    req = HarvestRequest(recipe=recipe, session_repair=prep, respect_robots=False, **options(tmp_path))
    before = len(state["calls"])
    result = await harvest(req, tmp_path / "job")
    assert result["status"] == "partial" and result["records"] == 17, result
    assert result["session_repairs"][0]["status"] == "failed"
    assert result["metrics"]["requests"] == len(state["calls"]) - before
    p = ProfileLease("fixture", tmp_path / "profiles")
    assert p.data["access_bindings"] == material
    p.close()
    state["bad_renewal"] = False
    assert (await harvest(req, tmp_path / "job"))["status"] == "complete"
    assert output_ids(tmp_path / "job") == list(range(2, 102, 2))


def test_legacy_raw_query_binding_is_still_exact(tmp_path):
    source = BASE + "/FeatureServer/0/query?where=1%3D1&token=" + PRIVATE
    p = new_profile(tmp_path)
    context = request_context(source, separate_parameters=False)
    key = binding_key(p.data["id"], context)
    entry = dict(context=context, headers={}, revision=1, observed_at=1)
    entry["integrity_hash"] = fingerprint(entry)
    p.data["access_bindings"] = {key: entry}
    assert p.operation_key(source) == key
    assert p.operation_key(source.replace(PRIVATE, "different")) != key
    p.close()


@pytest.mark.parametrize(
    "path,content_type,allowed",
    [
        ("/FeatureServer/0/query", "application/x-www-form-urlencoded", True),
        ("/FeatureServer/0/query", "application/json", False),
        ("/FeatureServer/0/deleteFeatures", "application/x-www-form-urlencoded", False),
        ("/search", "application/x-www-form-urlencoded", False),
    ],
)
def test_browser_read_classification_keeps_forms_specific(path, content_type, allowed):
    from types import SimpleNamespace
    from magic_scraper.explore import post_is_read

    req = SimpleNamespace(
        url=BASE + path,
        method="POST",
        post_data=urlencode({**PARAMS, "token": PRIVATE}),
        headers={"content-type": content_type},
    )
    assert post_is_read(req, SimpleNamespace(allowed_read_posts=[])) is allowed


async def test_form_capture_acquisition_owns_encoding_and_reuses(arcgis_site, tmp_path):
    from magic_scraper.acquisition import acquire_site
    from magic_scraper.acquisition_spec import AcquisitionRequest
    from magic_scraper.artifacts import write_bundle
    from pathlib import Path

    base, state = arcgis_site
    source = setup(state, base, "form")
    origin = base.split("/arcgis/")[0]
    p = new_profile(tmp_path, base=origin)
    p.close()
    d = Discovery(
        DiscoveryRequest(
            url=origin,
            access_profile="fixture",
            profiles_dir=str(tmp_path / "profiles"),
            requests_dir=str(tmp_path / "requests"),
            allow_private=True,
            respect_robots=False,
        )
    )
    url, method, body, headers = observed(source, "form")
    ingest_exchange(
        d,
        url,
        method,
        200,
        json.dumps({"features": [{"attributes": {"OID": 2}}]}),
        request_body=body,
        request_headers=headers,
    )
    write_bundle(d.report(), tmp_path / "capture")
    await d.transport.close()
    request = AcquisitionRequest(
        discovery=dict(
            url=origin + "/robots.txt",
            access_profile="fixture",
            profiles_dir=str(tmp_path / "profiles"),
            allow_private=True,
            respect_robots=False,
            conventional_documents=False,
            delay=0,
            max_depth=0,
        ),
        capture_imports=[
            dict(path=str(tmp_path / "capture/api-captures.jsonl"), requests_dir=str(tmp_path / "requests"))
        ],
        harvest={"delay": 0},
        follow_record_links=False,
    )
    out = tmp_path / "acquisition"
    result = await acquire_site(request, out)
    assert result["pipeline_exhausted"], result
    jobs = [json.loads(line) for line in (out / "jobs.jsonl").read_text().splitlines()]
    api = next(job for job in jobs if job["kind"] == "api")
    records = [
        json.loads(line) for line in Path(api["artifacts"]["dataset"]["path"]).read_text().splitlines()
    ]
    assert [row["attributes"]["OID"] for row in records] == list(range(2, 102, 2))
    calls = len(state["calls"])
    for template in (tmp_path / "requests").glob("*.json"):
        template.unlink()
    assert (await acquire_site(request, out))["pipeline_exhausted"]
    assert len(state["calls"]) == calls
    for path in out.rglob("*"):
        if path.is_file():
            assert PRIVATE.encode() not in path.read_bytes(), path


@pytest.mark.parametrize("location", ["query", "form"])
@pytest.mark.parametrize("name", ["token", "apiKey"])
async def test_private_parameters_do_not_follow_redirects_or_reach_robots(tmp_path, location, name):
    source = BASE + "/FeatureServer/0/query"
    method, body, encoding = ("POST", {"f": "json"}, "form") if location == "form" else ("GET", None, None)
    p = new_profile(tmp_path)
    raw_url = source + "?" + urlencode({name: PRIVATE}) if location == "query" else source
    raw_body = {**body, name: PRIVATE} if body is not None else None
    key = p.observe_headers(raw_url, {}, method, raw_body, body_encoding=encoding)
    calls = []

    def reply(req):
        calls.append(req)
        if req.url.path == "/robots.txt":
            assert name not in req.url.params
            return httpx.Response(200, text="User-agent: *\nDisallow:")
        params = dict(parse_qsl(req.content.decode())) if location == "form" else dict(req.url.params)
        assert params[name] == PRIVATE
        return httpx.Response(302, headers={"location": BASE + "/foreign"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        t = Transport(DiscoveryRequest(url=source, allow_private=True, delay=0), profile=p, client=client)
        try:
            await t.get(BASE + "/robots.txt")
            result = await t.request(
                method, source, json_body=body, body_encoding=encoding, read_only=True, access_binding=key
            )
            assert len(calls) == 2 and result.status_code == 302
            assert PRIVATE not in json.dumps(result.model_dump())
        finally:
            await t.close()
    p.close()


@pytest.mark.parametrize("mode", ["query", "form"])
async def test_one_request_budget_includes_failed_native_auth(arcgis_site, tmp_path, mode):
    base, state = arcgis_site
    source = setup(state, base, mode)
    p = new_profile(tmp_path, base=base.split("/arcgis/")[0])
    url, method, body, headers = observed(source, mode)
    key = p.observe_headers(url, headers, method, body)
    p.close()
    state["auth"]["0"] += "-expired"
    recipe = dict(url=source, access_binding=key)
    if mode == "form":
        recipe.update(method="POST", form_body=PARAMS)
    req = HarvestRequest(recipe=recipe, max_requests=1, respect_robots=False, **options(tmp_path))
    result = await harvest(req, tmp_path / "job")
    assert result["status"] == "partial" and result["reason"] == "fetch:authentication_required"
    assert result["metrics"]["requests"] == len(state["calls"]) == 1
    assert (await harvest(req, tmp_path / "job"))["metrics"]["requests"] == 0
    assert len(state["calls"]) == 1


@pytest.mark.parametrize("child", ["attachments", "relationships"])
@pytest.mark.parametrize("private_template", [False, True])
async def test_form_version_selection_cannot_fall_through_to_current_children(
    arcgis_site, tmp_path, child, private_template
):
    from contextlib import ExitStack
    from magic_scraper.attachments import AttachmentRequest, AttachmentJob
    from magic_scraper.related_source import open_arcgis_seeds
    from magic_scraper.related_spec import RelatedRequest

    base, state = arcgis_site
    state["ids"] = [1, 2, 3]
    source = tmp_path / "source"
    body = {**PARAMS, "gdbVersion": "branch-selection"}
    recipe = dict(url=base + "/0/query", method="POST", form_body=body)
    if private_template:
        recipe = dict(
            url=recipe["url"],
            method="POST",
            body_encoding="form",
            request_ref=save_request(
                recipe["url"], "POST", body, tmp_path / "requests", body_encoding="form"
            ),
        )
    result = await harvest(
        HarvestRequest(
            recipe=recipe,
            requests_dir=str(tmp_path / "requests"),
            allow_private=True,
            respect_robots=False,
            delay=0,
        ),
        source,
    )
    assert result["status"] == "complete", result
    before = len(state["calls"])
    with ExitStack() as stack, pytest.raises(ValueError, match="Historical/versioned"):
        if child == "attachments":
            worker = AttachmentJob(AttachmentRequest(source_dir=str(source)), tmp_path / "attachments")
            worker.prepare_source(stack)
        else:
            open_arcgis_seeds(RelatedRequest(source_dir=str(source)), stack)
    assert len(state["calls"]) == before
