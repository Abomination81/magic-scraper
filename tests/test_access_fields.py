# ruff: noqa: F811
"""Real-browser tests for new field controls, marks, and a hanging failed SDK call."""

import json

import pytest

from test_access_dialogs import add_enrichment_fixture, run
from test_tableau import tableau_site  # noqa: F401


def fields_fixture(
    state, *, failure=False, wrong_binding=False, ambiguous=False, drift=False, bad_mark=False
):
    add_enrichment_fixture(state)
    extra = r"""
ds.fields=[{id:'opaque',name:'Hidden Code',dataType:'string',isHidden:true,isGenerated:false,
 role:'dimension',columnType:'discrete'},
 {id:'system',name:'Auxiliary Field',dataType:'string',isHidden:false,isGenerated:false}];
const created=new Set(),originalApply=sheet.applyFilterAsync,originalFilters=sheet.getFiltersAsync;
sheet.applyFilterAsync=async(field,values,type)=>{
 if(ds.fields.some(f=>f.name===field)){
  if(field==='Unavailable'){try{await call('categorical-filter',{field,values,type})}catch{};return new Promise(()=>{});}
  await call('categorical-filter',{field,values,type});created.add(field);
 }else await originalApply(field,values,type);
};
sheet.getFiltersAsync=async()=>[...await originalFilters(),...Array.from(created).map(name=>({
 fieldName:name,filterType:'categorical',isAllSelected:true,isExcludeMode:false,appliedValues:[],
 getFieldAsync:async()=>({id:BINDING,dataSource:ds}),
 getDomainAsync:async()=>({values:VALUES.map(x=>new Value(x))})
}))];
export const SelectionUpdateType={Replace:'replace'};
sheet.selectMarksByValueAsync=async()=>{await call('select-by-value')};
sheet.getSelectedMarksAsync=async()=>{await call('get-selection');return {data:[{
 columns:[{fieldId:'category',fieldName:'Category',dataType:'string',index:0},
  {fieldId:'mark_extra',fieldName:'Mark Extra',dataType:'string',index:1}],
 data:[[new Value(MARK_IDENTITY),new Value('PRIVATE_MARK_SENTINEL')]]}]}};
""".replace(
        "BINDING", "'incorrect'" if wrong_binding else "'none:'+ds.fields.find(f=>f.name===name).id+':nk'"
    )
    extra = extra.replace("VALUES", "['A','B']" if ambiguous else "['PRIVATE_FIELD_SENTINEL']")
    extra = extra.replace("MARK_IDENTITY", "'wrong'" if bad_mark else "query.filters.Category[0]")
    if failure:
        extra += "ds.fields.unshift({id:'missing',name:'Unavailable',dataType:'string',isGenerated:false,isHidden:false});\n"
        state["metadata_failures"] = {
            "categorical-filter:Unavailable": (
                400,
                {
                    "errorResponseType": "DataSourceConnectionAttempt",
                    "ErrorMessage": "PRIVATE_CONNECTION_SENTINEL",
                },
            )
        }
    if drift:
        extra += "const oldPage=Reader.prototype.getPageAsync;Reader.prototype.getPageAsync=async function(n){const p=await oldPage.call(this,n);if(created.size)p.data[0][0]=new Value('drifted');return p};\n"
    state["sdk"] = state["sdk"].replace(
        "export const TableauEventType=", extra + "\nexport const TableauEventType="
    )
    state["metadata_commands"] = {"select-by-value": {}, "get-selection": {}}


def paths(data, command):
    return [p for p in data["paths"] if p["recipe"].get("command") == command]


def test_dynamic_hidden_field_and_mark_access_verified_in_fresh_contexts(tableau_site, tmp_path):
    base, state = tableau_site
    fields_fixture(state)
    data = run(base + "/views/Fixture/View", tmp_path / "out", discover_dialogs=False)
    assert data["status"] == "complete", data
    assert all(p["verification"] == "fresh_context_verified" for p in paths(data, "access_dynamic_domain"))
    assert paths(data, "access_selected_marks")[0]["verification"] == "fresh_context_verified"
    hidden = next(f for f in data["fields"] if f["field"]["name"] == "Hidden Code")
    assert hidden["metadata"]["hidden"] is True and hidden["metadata"]["generated"] is False
    assert len(data["passes"]) == 2 and all(p["evidence"]["context_closed"] for p in data["passes"])
    assert "PRIVATE_" not in json.dumps(data)
    assert "probeToken" not in json.dumps(data)


def test_http_rejection_finishes_hanging_sdk_probe_and_continues(tableau_site, tmp_path):
    base, state = tableau_site
    fields_fixture(state, failure=True)
    data = run(base + "/views/Fixture/View", tmp_path / "out", discover_dialogs=False, tableau_load_timeout=4)
    p = next(
        p for p in paths(data, "access_dynamic_domain") if p["recipe"]["arguments"]["field"] == "Unavailable"
    )
    assert p["details"]["code"] == "datasource_connection_attempt_failed", data
    assert p["verification"] == "not_proven"
    assert any(p["verification"] == "fresh_context_verified" for p in paths(data, "access_dynamic_domain"))
    assert data["status"] == "complete", data
    assert "PRIVATE_" not in json.dumps(data)


@pytest.mark.parametrize("setting", ["wrong_binding", "ambiguous", "drift"])
def test_unproven_dynamic_lookup_never_verified(tableau_site, tmp_path, setting):
    base, state = tableau_site
    fields_fixture(state, **{setting: True})
    data = run(base + "/views/Fixture/View", tmp_path / "out", discover_dialogs=False)
    assert not any(
        p["verification"] == "fresh_context_verified" for p in paths(data, "access_dynamic_domain")
    )
    if setting == "drift":
        assert "tableau:field_probe_state_drift" in data["deferred"]


def test_selected_mark_must_match_current_identity(tableau_site, tmp_path):
    base, state = tableau_site
    fields_fixture(state, bad_mark=True)
    data = run(base + "/views/Fixture/View", tmp_path / "out", discover_dialogs=False)
    p = paths(data, "access_selected_marks")[0]
    assert p["verification"] == "not_proven" and not p["details"]["mark_identity_confirmed"]


def test_schema_probe_budget_is_reported(tableau_site, tmp_path):
    base, state = tableau_site
    fields_fixture(state)
    data = run(
        base + "/views/Fixture/View", tmp_path / "out", discover_dialogs=False, max_schema_field_probes=1
    )
    assert "schema_field_probe_limit" in data["deferred"] and data["status"] == "partial"
    assert len(paths(data, "access_dynamic_domain")) == 1


def test_continuous_measure_does_not_receive_a_categorical_filter(tableau_site, tmp_path):
    base, state = tableau_site
    fields_fixture(state)
    state["sdk"] = state["sdk"].replace(
        "id:'system',name:'Auxiliary Field'",
        "id:'system',role:'measure',columnType:'continuous',name:'Auxiliary Field'",
    )
    data = run(base + "/views/Fixture/View", tmp_path / "out", discover_dialogs=False)
    p = next(
        p
        for p in paths(data, "access_dynamic_domain")
        if p["recipe"]["arguments"]["field"] == "Auxiliary Field"
    )
    assert p["details"]["code"] == "categorical_probe_not_applicable" and p["verification"] == "not_proven"
    assert not any(
        name == "categorical-filter" and body.get("field") == "Auxiliary Field"
        for name, body in state["calls"]
    )
    assert data["coverage"]["unverified_nongenerated_fields"] == 1


def test_generated_dimension_is_not_used_as_a_filter(tableau_site, tmp_path):
    base, state = tableau_site
    fields_fixture(state)
    state["sdk"] = state["sdk"].replace(
        "id:'system',name:'Auxiliary Field',dataType:'string',isHidden:false,isGenerated:false",
        "id:'system',name:'Measure Names',role:'dimension',columnType:'discrete',isGenerated:true",
    )
    data = run(base + "/views/Fixture/View", tmp_path / "out", discover_dialogs=False)
    p = next(
        p
        for p in paths(data, "access_dynamic_domain")
        if p["recipe"]["arguments"]["field"] == "Measure Names"
    )
    assert p["details"]["code"] == "generated_field_requires_existing_reader"
    assert p["verification"] == "not_proven"
    assert not any(
        name == "categorical-filter" and body.get("field") == "Measure Names" for name, body in state["calls"]
    )
    assert data["coverage"]["unverified_generated_fields"] == 1
    assert data["status"] == "complete"
    assert paths(data, "access_selected_marks")[0]["verification"] == "fresh_context_verified"


def test_multirow_mark_result_is_not_a_verified_single_entity(tableau_site, tmp_path):
    base, state = tableau_site
    fields_fixture(state)
    state["sdk"] = state["sdk"].replace(
        "new Value('PRIVATE_MARK_SENTINEL')]]",
        "new Value('PRIVATE_MARK_SENTINEL')],[new Value('other'),new Value('PRIVATE_MARK_2')]]",
    )
    data = run(base + "/views/Fixture/View", tmp_path / "out", discover_dialogs=False)
    p = paths(data, "access_selected_marks")[0]
    assert p["verification"] == "not_proven" and p["details"]["probe_rows"] == 2
    assert "tableau_metadata_item_limit" in data["deferred"]
    assert "PRIVATE_" not in json.dumps(data)


def test_fresh_sdk_worksheet_wrappers_keep_stable_identity(tableau_site, tmp_path):
    base, state = tableau_site
    fields_fixture(state)
    state["sdk"] = state["sdk"].replace(
        " async connectedCallback(){",
        """ async connectedCallback(){
     const original=this.workbook.activeSheet;
     Object.defineProperty(this.workbook,'activeSheet',{get:()=>({...original,worksheets:original.worksheets.map(x=>({...x}))})});
    """,
    )
    data = run(base + "/views/Fixture/View", tmp_path / "out", discover_dialogs=False)
    assert data["status"] == "complete" and all(
        p["verification"] == "fresh_context_verified" for p in paths(data, "access_dynamic_domain")
    ), data
