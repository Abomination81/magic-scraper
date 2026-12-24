"""Native inventory and automatic multi-reader acquisition over real HTTP/Chromium."""

import json
import sqlite3

import pytest

import test_tableau as fixtures
from test_tableau_access import prep, TOKEN, assert_private

from magic_scraper.acquisition import acquire_site
from magic_scraper.acquisition_spec import AcquisitionRequest
from magic_scraper.acquisition_store import AcquisitionStore
from magic_scraper.recipes import CollectionRecipe
from magic_scraper.sessions import prepare_session
from magic_scraper.tableau_inventory import inventory_tableau
from magic_scraper.tableau_inventory_spec import TableauInventoryRequest

tableau_site = fixtures.tableau_site
SECOND = r"""
async function namedReader(mode,size){return new Reader(await call('create-'+mode+'-data-table-reader',
 {mode,size,query,worksheet:'Odd rows'}));}
const second={...sheet,name:'Odd rows',
 getSummaryDataReaderAsync:async(size)=>namedReader('summary',size),
 getUnderlyingTableDataReaderAsync:async(id,size)=>namedReader('underlying',size),
 getDataSourcesAsync:async()=>[{...ds,getLogicalTableDataReaderAsync:async(id,size)=>namedReader('logical',size)}]};
"""
MULTI = fixtures.SDK.replace(
    "export const TableauEventType", SECOND + "\nexport const TableauEventType"
).replace("worksheets:[sheet]", "worksheets:[sheet,second]")


def configure(state):
    state.update(sdk=MULTI, worksheet_categories={"Odd rows": "odd"}, cap=113)


def request(base, **kwargs):
    return TableauInventoryRequest(
        recipe=CollectionRecipe(url=base + "/views/Fixture/View", adapter="tableau"),
        allow_private=True,
        respect_robots=False,
        browser="chromium",
        delay=0,
        timeout=10,
        max_seconds=120,
        **kwargs,
    )


def workflow(base, **kwargs):
    values = dict(
        discovery=dict(
            url=base + "/catalog",
            allow_private=True,
            respect_robots=False,
            delay=0,
            browser="off",
            max_depth=1,
            max_pages=10,
            conventional_documents=False,
        ),
        tableau={},
        harvest=dict(browser="chromium", delay=0, timeout=10, max_seconds=120),
        follow_record_links=False,
        max_seconds=180,
    )
    values.update(kwargs)
    return AcquisitionRequest.model_validate(values)


def read_lines(path):
    from pathlib import Path

    return [json.loads(line) for line in Path(path).read_text().splitlines()]


async def test_inventory_resumes_units_and_checks_fresh_context(tableau_site, tmp_path):
    base, state = tableau_site
    configure(state)
    req = request(base, max_pages=1)
    results = []
    for _ in range(6):
        results.append(await inventory_tableau(req, tmp_path / "inventory"))
    assert [x["pages_this_run"] for x in results] == [1] * 6
    final = results[-1]
    assert final["accepted"] and final["states"] == {"verified": 3}, final
    assert final["operations"] == 2
    assert sum(x["verified_units_this_run"] for x in results) == 3
    assert len([x for x in state["http_calls"] if x[1].endswith("min.js")]) == 6
    assert len(state["http_calls"]) == sum(x["metrics"]["requests"] for x in results)
    ops = read_lines(final["artifacts"]["operations"]["path"])
    assert {x["recipe"]["tableau"]["worksheet"] for x in ops} == {"Rows", "Odd rows"}
    before = len(state["http_calls"])
    reused = await inventory_tableau(req, tmp_path / "inventory")
    assert reused["accepted"] and reused["metrics"]["requests"] == 0
    assert len(state["http_calls"]) == before


@pytest.mark.parametrize("known_origin", [False, True])
async def test_discovered_view_automatically_collects_exact_readers(tableau_site, tmp_path, known_origin):
    base, state = tableau_site
    configure(state)
    req = workflow(base, tableau={"origins": [base] if known_origin else []})
    final = await acquire_site(req, tmp_path / "flow")
    assert final["pipeline_exhausted"], read_lines(final["artifacts"]["jobs"]["path"])
    assert final["jobs"] == 4
    assert final["requests_this_run"] == len(state["http_calls"])
    jobs = read_lines(final["artifacts"]["jobs"]["path"])
    native = next(x for x in jobs if x["kind"] == "tableau")
    assert native["result"]["operations"] == 2
    for child in (x for x in jobs if x["kind"] == "api"):
        rows = read_lines(child["artifacts"]["dataset"]["path"])
        odd = child["spec"]["tableau"]["worksheet"] == "Odd rows"
        assert [r["values"]["Name"] for r in rows] == [
            f"Name {i:05}" for i in range(2507) if not odd or i % 2
        ]
        assert child["parent"] == native["id"]
    sources = [
        r["source"]
        for r in read_lines(final["artifacts"]["associations"]["path"])
        if "inventory" in r["source"]
    ]
    assert len(sources) == 2 and all(
        r["inventory_contract"] == native["result"]["inventory_contract"] for r in sources
    )
    assert all(
        r["inventory_artifact"]["sha256"] == native["artifacts"]["inventory"]["sha256"] for r in sources
    )
    count = len(state["http_calls"])
    reused = await acquire_site(req, tmp_path / "flow")
    assert reused["pipeline_exhausted"] and reused["requests_this_run"] == 0
    assert len(state["http_calls"]) == count


async def test_child_expiry_uses_explicit_derived_reader_probe(tableau_site, tmp_path):
    base, state = tableau_site
    configure(state)
    state.update(native_auth="header", native_token=TOKEN)
    preparation = prep(base, tmp_path, tableau={"sheet": "Dashboard", "worksheet": "Rows"})
    await prepare_session(preparation)
    state.update(expire_on_page=2, expire_worksheet="Odd rows")
    req = workflow(
        base, tableau={"origins": [base], "session_repairs": [preparation], "derive_reader_probes": True}
    )
    req.discovery.access_profile = "fixture"
    req.discovery.profiles_dir = str(tmp_path / "profiles")
    before = len(state["http_calls"])
    result = await acquire_site(req, tmp_path / "flow")
    jobs = read_lines(result["artifacts"]["jobs"]["path"])
    assert result["pipeline_exhausted"], jobs
    assert len(state["http_calls"]) - before == result["requests_this_run"]
    child = next(x for x in jobs if x["kind"] == "api" and x["spec"]["tableau"]["worksheet"] == "Odd rows")
    assert child["result"]["records"] == 1253
    from pathlib import Path

    private_report = json.loads(Path(child["artifacts"]["report"]["path"]).read_text())
    assert private_report["session_repairs"][0]["status"] == "verified"
    assert len(private_report["session_repairs"][0]["probes"]) == 2
    assert_private(tmp_path / "flow")


@pytest.mark.parametrize("damage", ["raw", "hash", "parent"])
async def test_inventory_corruption_rejected_before_network(tableau_site, tmp_path, damage):
    base, state = tableau_site
    req = request(base)
    final = await inventory_tableau(req, tmp_path / "job")
    assert final["accepted"], final
    if damage == "raw":
        with sqlite3.connect(tmp_path / "job/job.sqlite3") as db:
            db.execute("UPDATE entries SET body='{}' WHERE kind='job'")
    else:
        store = AcquisitionStore(tmp_path / "job", req.inventory, name="job")
        with store.transaction():
            row = next(x for x in store.rows("job") if x["kind"] == "worksheet")
            row["metadata_hash" if damage == "hash" else "parent"] = "broken"
            store.put("job", row["id"], row)
        store.close()
    before = len(state["http_calls"])
    with pytest.raises(ValueError):
        await inventory_tableau(req, tmp_path / "job")
    assert len(state["http_calls"]) == before


async def test_metadata_limit_can_expand_without_changing_observed_prefix(tableau_site, tmp_path):
    base, state = tableau_site
    limited = request(base, inventory={"max_domain_values": 1})
    result = await inventory_tableau(limited, tmp_path / "job")
    assert not result["accepted"] and result["metadata_issues"] == 2, result
    assert result["operations"] == 1
    complete = await inventory_tableau(request(base), tmp_path / "job")
    assert complete["accepted"] and complete["verified_units_this_run"] == 1, complete
    assert complete["metrics"]["requests"] > 0


@pytest.mark.parametrize("change", ["published", "metadata", "prefix"])
async def test_changed_inventory_cannot_be_accepted(tableau_site, tmp_path, change):
    base, state = tableau_site
    req = request(base, max_pages=2, inventory={"max_domain_values": 1} if change == "prefix" else {})
    await inventory_tableau(req, tmp_path / "job")
    sdk = fixtures.SDK
    if change == "published":
        sdk = sdk.replace("Fixture workbook", "Changed workbook")
    elif change == "metadata":
        sdk = sdk.replace("fieldName:'Amount'", "fieldName:'Changed amount'")
    else:
        sdk = sdk.replace("['all','north']", "['different','north']")
    state["sdk"] = sdk
    result = await inventory_tableau(request(base), tmp_path / "job")
    assert result["status"] == "failed" and "changed" in result["reason"], result
    count = len(state["http_calls"])
    again = await inventory_tableau(request(base), tmp_path / "job")
    assert again["status"] == "failed" and again["metrics"]["requests"] == 0
    assert len(state["http_calls"]) == count


async def test_selected_modes_metadata_caps_and_operation_limit(tableau_site, tmp_path):
    base, state = tableau_site
    state["sdk"] = (
        fixtures.SDK.replace(
            "const tables=[{id:'table-1',caption:'Fixture records'}];",
            "const tables=[{id:'table-1',caption:'Fixture records'},{id:'table-2',caption:'More records'}];",
        )
        .replace(
            "getDataSourcesAsync:async()=>[ds]", "getDataSourcesAsync:async()=>[ds,{...ds,id:'source-2'}]"
        )
        .replace(
            "getUnderlyingTablesAsync:async()=>call('api-get-worksheet-logical-table-ids')",
            "getUnderlyingTablesAsync:async()=>tables",
        )
    )
    policy = dict(modes=["summary", "underlying", "datasource"], max_tables=1, max_datasources=1)
    first = await inventory_tableau(request(base, inventory=policy), tmp_path / "job")
    assert not first["accepted"] and first["operations"] == 3
    raised = {**policy, "max_tables": 10, "max_datasources": 10, "max_operations": 1}
    second = await inventory_tableau(request(base, inventory=raised), tmp_path / "job")
    assert second["reason"] == "operation_limit" and second["operations"] == 1, second
    final = await inventory_tableau(
        request(base, inventory={**raised, "max_operations": 10}), tmp_path / "job"
    )
    assert final["accepted"] and final["operations"] == 7, final
    assert final["metrics"]["requests"] == 0


async def test_permission_limited_metadata_retains_other_verified_readers(tableau_site, tmp_path):
    base, state = tableau_site
    configure(state)
    state["sdk"] = MULTI.replace(
        "const second={...sheet,name:'Odd rows',",
        "const second={...sheet,name:'Odd rows',"
        "getSummaryColumnsInfoAsync:async()=>{throw {errorCode:'permission_denied',message:'PermissionDenied'}},",
    )
    result = await acquire_site(workflow(base), tmp_path / "flow")
    jobs = read_lines(result["artifacts"]["jobs"]["path"])
    assert not result["pipeline_exhausted"]
    native = next(x for x in jobs if x["kind"] == "tableau")
    assert native["status"] == "partial" and native["result"]["metadata_issues"] == 1
    assert [x["status"] for x in jobs if x["kind"] == "api"] == ["complete", "complete"]
    count = len(state["http_calls"])
    assert (await acquire_site(workflow(base), tmp_path / "flow"))["requests_this_run"] == 0
    assert len(state["http_calls"]) == count
    state["sdk"] = MULTI
    repaired = await acquire_site(workflow(base, retry_failed=True), tmp_path / "flow")
    assert repaired["pipeline_exhausted"], read_lines(repaired["artifacts"]["jobs"]["path"])


async def test_job_and_stage_limits_resume_inventory_handoff(tableau_site, tmp_path):
    base, state = tableau_site
    configure(state)
    first = await acquire_site(workflow(base, max_stages_per_run=1), tmp_path / "flow")
    assert first["jobs"] == 2 and first["reason"] == "stage_run_budget"
    bounded = await acquire_site(workflow(base, max_jobs=2), tmp_path / "flow")
    assert bounded["reason"] == "job_limit" and bounded["jobs"] == 2
    calls = len([x for x in state["http_calls"] if x[1].endswith("min.js")])
    final = await acquire_site(workflow(base), tmp_path / "flow")
    assert final["pipeline_exhausted"] and final["jobs"] == 4
    assert len([x for x in state["http_calls"] if x[1].endswith("min.js")]) == calls + 2  # readers only


@pytest.mark.parametrize("cap", [1, 2, 4])
async def test_inventory_request_limit_is_accounted_and_resumable(tableau_site, tmp_path, cap):
    base, state = tableau_site
    configure(state)
    result = await inventory_tableau(request(base, max_requests=cap), tmp_path / "job")
    assert not result["accepted"] and result["metrics"]["requests"] <= cap
    assert result["metrics"]["requests"] == len(state["http_calls"])
    final = await inventory_tableau(request(base), tmp_path / "job")
    assert final["accepted"], final


async def test_recognition_origin_does_not_grant_scope_or_override_depth(tableau_site, tmp_path):
    base, state = tableau_site
    state["catalog"] = (
        '<a href="https://other.invalid/views/Fixture/View">Other</a><a href="/views/Fixture/View">Here</a>'
    )
    req = workflow(base, tableau={"origins": [base, "https://other.invalid"]})
    req.discovery.max_depth = 0
    first = await acquire_site(req, tmp_path / "flow")
    assert first["jobs"] == 1 and not first["pipeline_exhausted"]
    assert state["http_calls"] == [("GET", "/catalog")]
    req.discovery.max_depth = 1
    final = await acquire_site(req, tmp_path / "flow")
    assert final["pipeline_exhausted"] and final["jobs"] == 3
    assert not any(path == "/views/Fixture/View" for _, path in state["http_calls"])


def test_default_serialization_and_exact_repair_selection(tmp_path):
    from magic_scraper.acquisition import Acquisition
    from magic_scraper.acquisition_tableau import repair_for
    from magic_scraper.session_repair import matches_probe

    base = "https://publisher.test"
    legacy = AcquisitionRequest(discovery={"url": base})
    assert "tableau" not in legacy.model_dump()
    assert "tableau_origins" not in legacy.discovery.model_dump()
    assert "tableau_state_hash" not in CollectionRecipe(url=base).model_dump()
    preparation = prep(base, tmp_path, tableau={"sheet": "Dashboard", "worksheet": "Rows"})
    req = workflow(base, tableau={"session_repairs": [preparation]})
    a = Acquisition(req, tmp_path / "flow")
    exact = CollectionRecipe(
        url=base + "/views/Fixture/View",
        adapter="tableau",
        tableau={"sheet": "Dashboard", "worksheet": "Rows"},
    )
    other = exact.model_copy(update={"tableau": exact.tableau.model_copy(update={"worksheet": "Other"})})
    assert matches_probe(exact, preparation) and not matches_probe(other, preparation)
    assert repair_for(a, other) is None and repair_for(a, exact) == preparation
    req.tableau.derive_reader_probes = True
    assert len(repair_for(a, other).probes) == 2
    req.tableau.session_repairs.append(preparation.model_copy(update={"ready_selector": "#different"}))
    with pytest.raises(ValueError, match="Multiple"):
        repair_for(a, exact)
    with pytest.raises(ValueError, match="Multiple"):
        repair_for(a, other, inventory=True)


async def test_inventory_selection_hash_rejects_changed_default_before_rows(tableau_site, tmp_path):
    from magic_scraper.harvest import harvest, HarvestRequest

    base, state = tableau_site
    final = await inventory_tableau(request(base), tmp_path / "inventory")
    recipe = read_lines(final["artifacts"]["operations"]["path"])[0]["recipe"]
    assert recipe["tableau_state_hash"]
    state["sdk"] = fixtures.SDK.replace("Region:'all'", "Region:'north'")
    result = await harvest(
        HarvestRequest(recipe=recipe, allow_private=True, respect_robots=False, delay=0, browser="chromium"),
        tmp_path / "rows",
    )
    assert result["status"] == "failed" and result["reason"] == "tableau_inventory_selection_changed"
    assert result["records"] == 0
    assert not any(name == "get-data-table-reader-page" for name, _ in state["calls"])


async def test_published_sheet_and_worksheet_caps_expand_without_replaying_verified_units(
    tableau_site, tmp_path
):
    base, state = tableau_site
    configure(state)
    state["sdk"] = (
        MULTI.replace("worksheets:[sheet,second]", "worksheets:[sheet]")
        .replace(
            "publishedSheetsInfo:[{name:'Dashboard',sheetType:'dashboard',index:0}]",
            "publishedSheetsInfo:[{name:'Dashboard',sheetType:'dashboard',index:0},{name:'Other board',sheetType:'dashboard',index:1}]",
        )
        .replace(
            "await call('activate-sheet',{name});",
            "await call('activate-sheet',{name});"
            "this.workbook.activeSheet={name,sheetType:'dashboard',worksheets:name==='Dashboard'?[sheet]:[second]};",
        )
    )
    first = await inventory_tableau(request(base, inventory={"max_sheets": 1}), tmp_path / "job")
    assert first["reason"] == "published_sheet_limit" and first["operations"] == 1, first
    second = await inventory_tableau(request(base, inventory={"max_worksheets": 1}), tmp_path / "job")
    assert second["reason"] == "worksheet_limit" and second["operations"] == 1, second
    assert second["pages_this_run"] == 2  # newly captured/verified second sheet
    final = await inventory_tableau(request(base), tmp_path / "job")
    assert final["accepted"] and final["operations"] == 2 and final["pages_this_run"] == 2, final


async def test_shared_request_budget_and_duplicate_view_lineage(tableau_site, tmp_path):
    base, state = tableau_site
    req = workflow(base, tableau={"origins": [base]}, max_requests=1)
    from magic_scraper.frontier_spec import ResourceItem

    req.discovery.resources = [ResourceItem(url=base + "/views/Fixture/View#1", kind="api")]
    first = await acquire_site(req, tmp_path / "flow")
    assert first["requests_this_run"] == 1 and first["reason"] == "request_or_byte_budget"
    assert first["jobs"] == 2
    req.max_requests = 1000
    final = await acquire_site(req, tmp_path / "flow")
    assert final["pipeline_exhausted"] and final["jobs"] == 3
    jobs = read_lines(final["artifacts"]["jobs"]["path"])
    native = next(x for x in jobs if x["kind"] == "tableau")
    sources = [x for x in read_lines(final["artifacts"]["associations"]["path"]) if x["job"] == native["id"]]
    assert len(sources) == 2
