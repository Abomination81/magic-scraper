"""Authenticated SDK reads, derived request scope, and verified renewal over real HTTP/Chromium."""

import json

import pytest

import test_tableau as fixtures
from test_operation_sessions import new_profile

from magic_scraper.harvest import harvest
from magic_scraper.session_probe import SessionProbe
from magic_scraper.sessions import PrepareSessionRequest, ProfileLease, prepare_session
from magic_scraper.tableau_access import TableauAccess

tableau_site = fixtures.tableau_site
TOKEN = "synthetic-tableau-private-a32"


def prep(base, tmp_path, **kwargs):
    return PrepareSessionRequest(
        url=base + "/prepare",
        access_profile="fixture",
        profiles_dir=str(tmp_path / "profiles"),
        ready_selector="#ready",
        browser="chromium",
        allow_private=True,
        respect_robots=False,
        delay=0,
        timeout=10,
        max_requests=100,
        probes=[SessionProbe(url=base + "/views/Fixture/View", response_kind="tableau", **kwargs)],
    )


def collection(base, tmp_path, binding, **kwargs):
    recipe = {"url": base + "/views/Fixture/View", "access_binding": binding, "page_size": 1000}
    recipe.update(kwargs.pop("recipe", {}))
    return fixtures.request(
        base,
        recipe=recipe,
        access_profile="fixture",
        profiles_dir=str(tmp_path / "profiles"),
        respect_robots=False,
        timeout=10,
        max_seconds=90,
        **kwargs,
    )


def assert_private(directory):
    for path in directory.rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            assert TOKEN.encode() not in data, path
            assert b"private-runtime-" not in data, path


@pytest.mark.parametrize("explicit", [False, True])
async def test_bound_header_collection_reuse_and_no_asset_leak(tableau_site, tmp_path, explicit):
    base, state = tableau_site
    state.update(native_auth="header", native_token=TOKEN, cap=1000, native_start=explicit)
    p = new_profile(tmp_path, base=base)
    binding = p.observe_headers(base + "/views/Fixture/View", {"Authorization": TOKEN})
    p.close()
    req = collection(base, tmp_path, binding if explicit else "")
    result = await harvest(req, tmp_path / "job")
    assert result["status"] == "complete", result
    assert result["records"] == 2507
    calls = state["native_calls"]
    assert len(calls) == result["metrics"]["requests"]
    for method, path, headers in calls:
        assert {k.lower(): v for k, v in headers.items()}.get("authorization") == (
            TOKEN if method == "POST" else None
        ), path
    phases = result["metrics"]["native_access"]["phase_requests"]
    assert sum(phases.values()) == len(calls) - 1  # publisher SDK asset
    before = (tmp_path / "job/records.jsonl").read_bytes()
    count = len(calls)
    reused = await harvest(req, tmp_path / "job")
    assert reused["metrics"]["requests"] == 0
    assert count == len(state["native_calls"])
    assert (tmp_path / "job/records.jsonl").read_bytes() == before
    assert_private(tmp_path / "job")


@pytest.mark.parametrize("kind,code", [("header", 401), ("header", 403), ("cookie", 401)])
async def test_native_reader_probe_expiry_renewal_and_prefix_replay(tableau_site, tmp_path, kind, code):
    base, state = tableau_site
    state.update(native_auth=kind, native_token=TOKEN, cap=1000, native_code=code)
    preparation = prep(base, tmp_path)
    prepared = await prepare_session(preparation)
    assert prepared["http_access_verified"]
    receipt = prepared["probes"][0]
    assert receipt["sample_rows"] == 25 and receipt["source_rows"] == 2507
    state["expire_on_page"] = 2
    before = len(state["native_calls"])
    req = collection(base, tmp_path, receipt["access_binding"], session_repair=preparation)
    result = await harvest(req, tmp_path / "job")
    assert result["status"] == "complete", result
    assert result["records"] == 2507
    assert len(result["session_repairs"]) == 1
    assert result["session_repairs"][0]["status"] == "verified"
    assert result["metrics"]["requests"] == len(state["native_calls"]) - before
    assert result["adapter"]["replayed_pages_this_run"] == 4
    assert [r["values"]["Name"] for r in fixtures.rows(tmp_path / "job")] == [
        f"Name {i:05}" for i in range(2507)
    ]
    p = ProfileLease("fixture", tmp_path / "profiles")
    assert p.data["access"][base]["operations"] == {}
    p.close()
    assert_private(tmp_path / "job")
    before = len(state["native_calls"])
    assert (await harvest(req, tmp_path / "job"))["metrics"]["requests"] == 0
    assert len(state["native_calls"]) == before


async def test_renewal_cannot_append_changed_committed_prefix(tableau_site, tmp_path):
    base, state = tableau_site
    state.update(native_auth="header", native_token=TOKEN, cap=1000)
    preparation = prep(base, tmp_path)
    prepared = await prepare_session(preparation)
    state.update(expire_on_page=2, change_after_expiry=True)
    result = await harvest(
        collection(base, tmp_path, prepared["probes"][0]["access_binding"], session_repair=preparation),
        tmp_path / "job",
    )
    assert result["status"] == "failed" and result["reason"] == "tableau_reader_page_changed", result
    assert result["records"] == 1000
    assert fixtures.rows(tmp_path / "job")[0]["values"]["Name"] == "Name 00000"


async def test_failed_probe_preserves_profile_and_unrelated_gates(tableau_site, tmp_path):
    base, state = tableau_site
    state.update(native_auth="header", native_token=TOKEN, cap=1000)
    preparation = prep(base, tmp_path)
    prepared = await prepare_session(preparation)
    p = ProfileLease("fixture", tmp_path / "profiles")
    p.data["access"][base]["routes"] = {"/unrelated": {"kind": "forbidden"}}
    p.dirty = True
    p.close()
    profile = tmp_path / "profiles/fixture.json"
    before = profile.read_bytes()
    state["deny_native"] = True
    with pytest.raises(ValueError):
        await prepare_session(preparation)
    assert profile.read_bytes() == before
    result = await harvest(
        collection(base, tmp_path, prepared["probes"][0]["access_binding"], session_repair=preparation),
        tmp_path / "job",
    )
    assert result["status"] == "partial" and result["records"] == 0
    assert result["session_repairs"][0]["status"] == "failed"
    p = ProfileLease("fixture", tmp_path / "profiles")
    assert p.data["access"][base]["routes"]["/unrelated"]["kind"] == "forbidden"
    p.close()


async def test_other_view_wrong_session_and_write_never_receive_credentials(tableau_site, tmp_path):
    base, state = tableau_site
    attacks = [
        ("/views/Other/View", "GET"),
        ("/vizql/w/Other/v/View/bootstrapSession/sessions/evil", "POST"),
        ("/vizql/w/Fixture/v/View/sessions/other-session/commands/tabdoc/get-data-table-reader-page", "POST"),
        ("/vizql/w/Fixture/v/View/sessions/fixture-session/commands/tabdoc/delete-workbook", "POST"),
    ]
    code = "".join(
        "await fetch(" + json.dumps(url) + ",{method:" + json.dumps(method) + "}).catch(()=>{});"
        for url, method in attacks
    )
    code += "await fetch('/vizql/v_2026/javascripts/public.js');await fetch('/unrelated');"
    state.update(
        native_auth="header",
        native_token=TOKEN,
        cap=1000,
        sdk=fixtures.SDK.replace("async connectedCallback(){", "async connectedCallback(){" + code),
    )
    p = new_profile(tmp_path, base=base)
    binding = p.observe_headers(base + "/views/Fixture/View", {"Authorization": TOKEN})
    p.close()
    result = await harvest(collection(base, tmp_path, binding), tmp_path / "job")
    assert result["status"] == "complete", result
    observed = {path for _, path, _ in state["native_calls"]}
    assert all(url not in observed for url, _ in attacks)
    assert len(result["adapter"]["browser"]["blocked_requests"]) == 4
    for method, path, headers in state["native_calls"]:
        if method == "GET":
            assert "authorization" not in {k.lower() for k in headers}, path
    assert "/vizql/v_2026/javascripts/public.js" in observed
    assert "/unrelated" in observed
    assert_private(tmp_path / "job")


async def test_bound_redirect_does_not_forward_headers(tableau_site, tmp_path):
    base, state = tableau_site
    state.update(native_auth="header", native_token=TOKEN, cap=1000, native_redirect=True)
    p = new_profile(tmp_path, base=base)
    binding = p.observe_headers(base + "/views/Fixture/View", {"Authorization": TOKEN})
    p.close()
    result = await harvest(collection(base, tmp_path, binding), tmp_path / "job")
    assert result["status"] == "partial" and not result["records"], result
    assert not any(path == "/unrelated" for _, path, _ in state["native_calls"])


async def test_wrong_source_binding_rejected_before_browser_or_job(tableau_site, tmp_path):
    base, state = tableau_site
    p = new_profile(tmp_path, base=base)
    binding = p.observe_headers(base + "/views/Other/View", {"Authorization": TOKEN})
    p.close()
    with pytest.raises(ValueError, match="Tableau source differs"):
        await harvest(collection(base, tmp_path, binding), tmp_path / "job")
    assert not (tmp_path / "job").exists()
    assert not state["calls"]
    ProfileLease("fixture", tmp_path / "profiles").close()


@pytest.mark.parametrize("mode", ["summary", "underlying", "datasource"])
async def test_reader_probes_check_selected_mode_and_filters(tableau_site, tmp_path, mode):
    base, state = tableau_site
    state.update(native_auth="header", native_token=TOKEN, cap=1000)
    query = {"mode": mode, "filters": [{"field": "Category", "values": ["even"]}]}
    preparation = prep(base, tmp_path, tableau=query)
    prepared = await prepare_session(preparation)
    assert prepared["probes"][0]["source_rows"] == 1254
    result = await harvest(
        collection(
            base,
            tmp_path,
            prepared["probes"][0]["access_binding"],
            recipe={"tableau": query},
            session_repair=preparation,
        ),
        tmp_path / "job",
    )
    assert result["status"] == "complete" and result["records"] == 1254, result
    assert {r["_tableau"]["kind"] for r in fixtures.rows(tmp_path / "job")} == {mode}


async def test_repair_shares_request_budget_and_resumes_committed_rows(tableau_site, tmp_path):
    base, state = tableau_site
    state.update(native_auth="header", native_token=TOKEN, cap=1000)
    preparation = prep(base, tmp_path)
    prepared = await prepare_session(preparation)
    state["expire_on_page"] = 2
    req = collection(
        base, tmp_path, prepared["probes"][0]["access_binding"], session_repair=preparation, max_requests=7
    )
    before = len(state["native_calls"])
    result = await harvest(req, tmp_path / "job")
    assert result["status"] == "partial" and result["records"] == 1000, result
    assert result["metrics"]["requests"] == len(state["native_calls"]) - before <= 7
    assert result["session_repairs"][0]["status"] == "failed"
    result = await harvest(req.model_copy(update={"max_requests": 100}), tmp_path / "job")
    assert result["status"] == "complete" and result["records"] == 2507, result


async def test_native_rate_limit_preserves_cooldown_without_repair(tableau_site, tmp_path):
    base, state = tableau_site
    state.update(native_auth="header", native_token=TOKEN, cap=1000)
    preparation = prep(base, tmp_path)
    prepared = await prepare_session(preparation)
    state.update(deny_native=True, native_code=429)
    req = collection(base, tmp_path, prepared["probes"][0]["access_binding"], session_repair=preparation)
    result = await harvest(req, tmp_path / "job")
    assert result["status"] == "partial" and result["reason"] == "fetch:rate_limited", result
    assert result["session_repairs"] == []
    assert result["retry_after_at"] > 0


def test_authority_site_query_and_successful_bootstrap(tmp_path):
    base = "https://tableau.test"
    source = base + "/t/Team/views/Workbook/View?Region=North"
    p = new_profile(tmp_path, base=base)
    key = p.observe_headers(source, {"Authorization": TOKEN})
    access = TableauAccess(p, source, key)
    root = base + "/vizql/t/Team/w/Workbook/v/View"
    bootstrap = root + "/bootstrapSession/sessions/private-session"
    command = root + "/sessions/private-session/commands/tabdoc/get-data-table-reader-page"
    assert access.phase(source + "&:embed=y") == "view"
    assert not access.phase(source.replace("North", "South"))
    assert not access.phase(source + "&Unknown=Anything")
    assert not access.phase(command, "POST")
    assert access.phase(root + "/startSession/viewing?:embed=y&navType=0", "POST") == "start"
    assert access.phase(root + "/startSession/sessions/previous:0/viewing?:embed=y", "POST") == "start"
    assert not access.phase(root + "/startSession/viewing?Unknown=Anything", "POST")
    access.accepted(bootstrap, "bootstrap", 401)
    assert not access.phase(command, "POST")
    access.accepted(bootstrap, "bootstrap", 200)
    assert access.phase(command, "POST") == "reader"
    assert not access.phase(command.replace("/t/Team", ""), "POST")
    assert not access.phase(command.replace("private-session", "another"), "POST")
    assert not access.phase(bootstrap.replace("private-session", "another"), "POST")
    assert "private-session" not in json.dumps(access.report())
    from magic_scraper.tableau_browser import access_url

    assert "private-session" not in access_url(base + "/vizql/tilecache/private-session/image.png")
    p.close()


@pytest.mark.parametrize("variant", ["http", "other_view", "other_selection"])
async def test_renewal_requires_exact_reader_probe(tmp_path, variant):
    base = "http://127.0.0.1:1"
    preparation = prep(base, tmp_path)
    if variant == "http":
        preparation.probes = [SessionProbe(url=base + "/views/Fixture/View")]
    elif variant == "other_view":
        preparation.probes[0].url = base + "/views/Other/View"
    else:
        preparation.probes[0].tableau = {"worksheet": "Other"}
    with pytest.raises(ValueError, match="probe"):
        await harvest(collection(base, tmp_path, "", session_repair=preparation), tmp_path / "job")
    assert not (tmp_path / "job").exists()
