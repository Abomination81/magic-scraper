# ruff: noqa: F811
"""Metadata-only dialog discovery and verified field lookups in fresh contexts."""

import asyncio
import json
from pathlib import Path
import pytest

from magic_scraper.access_paths import discover_access
from magic_scraper.access_spec import AccessDiscoveryRequest
from magic_scraper.access_tableau_dialogs import bound_preview, parse_models
from magic_scraper.access_dialog_ui import download_route
from test_explore import ui_site, PAGES  # noqa: F401
from test_tableau import tableau_site, SDK  # noqa: F401


def run(url, out, **overrides):
    settings = dict(
        url=url,
        browser="chromium",
        allow_private=True,
        respect_robots=False,
        delay=0,
        max_seconds=90,
        max_states=8,
        max_actions=12,
        max_pages=2,
    )
    settings.update(overrides)
    result = asyncio.run(discover_access(AccessDiscoveryRequest(**settings), out))
    return json.loads(Path(result["report"]).read_text())


def model():
    fields = [
        {
            "fn": "[source-1].[none:Name:nk]",
            "fieldCaption": "Name",
            "dataType": "cstring",
            "isReferenced": True,
        },
        {
            "fn": "[source-1].[none:Extra:nk]",
            "fieldCaption": "Extra",
            "dataType": "cstring",
            "isReferenced": True,
        },
    ]
    return {
        "viewDataDialogTabPresModel": {
            "allColumns": [f["fn"] for f in fields],
            "underlyingDataTableColumns": fields,
            "totalRowCount": 1,
            "viewDataTablePagePresModel": {
                "pageInfo": {"uRowCount": 1, "uColumnCount": 2},
                "dataDictionary": {"values": ["PRIVATE_CELL_SENTINEL"]},
            },
        }
    }


def test_preview_bound_and_metadata_parser():
    assert json.loads(bound_preview('{"topN":100000,"maxRows":0,"other":9}')) == {
        "topN": 1,
        "maxRows": 1,
        "other": 9,
    }
    multipart = '--x\r\nContent-Disposition: form-data; name="topN"\r\n\r\n100000\r\n--x--'
    assert "\r\n\r\n1\r\n" in bound_preview(multipart)
    parsed = parse_models(model(), 500)
    assert [f["name"] for f in parsed[0]["observed_fields"]] == ["Name", "Extra"]
    assert "PRIVATE_CELL_SENTINEL" not in json.dumps(parsed)
    assert not download_route("https://test/vizql/w/Book/tempfile/sessions/new/layouts/12345/")
    assert download_route("https://test/vizql/w/Book/tempfile/sessions/new/export.csv")


def test_generic_export_dialog_discovers_extra_columns_without_export(ui_site, tmp_path, monkeypatch):
    base, hits, _ = ui_site
    monkeypatch.setitem(
        PAGES,
        "/export-inspect",
        """
<button id="export" onclick="document.querySelector('dialog').showModal()">Export</button>
<a href="/api/export">CSV</a>
<dialog aria-label="Export columns"><h2>Export columns</h2>
<label><input type="checkbox" data-field="name" checked>Name</label>
<label><input type="checkbox" data-field="hidden_id">Hidden ID</label>
<label><input type="radio" name="format" value="csv" checked>CSV</label>
<label><input type="radio" name="format" value="xlsx">Excel</label>
<button id="final" onclick="fetch('/api/export')">Download</button></dialog>""",
    )
    data = run(base + "/export-inspect", tmp_path / "out", probe_enrichment=False, timeout=120)
    paths = [p for p in data["paths"] if p["details"].get("scope") == "dialog_column_and_format_options"]
    assert any(any(f["id"] == "hidden_id" for f in p["fields"]) for p in paths), data
    assert all(p["details"]["final_download_invoked"] is False for p in paths)
    assert hits["/api/export"] == 0
    assert len(data["passes"]) == 2
    assert any(p["verification"] == "fresh_metadata_verified" for p in paths)


def add_enrichment_fixture(state):
    state["db"].execute("UPDATE data SET category='unique-'||ordinal")
    state["db"].commit()
    extra = """
const priorFilters=sheet.getFiltersAsync;
sheet.getFiltersAsync=async()=>[...await priorFilters(),{fieldName:'Extra Code',filterType:'categorical',isAllSelected:true,
 getDomainAsync:async()=>({values:(query.filters.Category?.length?['PRIVATE_EXTRA_SENTINEL']:['A','B']).map(v=>new Value(v))})},
 {fieldName:'Ambiguous',filterType:'categorical',isAllSelected:true,getDomainAsync:async()=>({values:['A','B'].map(v=>new Value(v))})}];
"""
    state["sdk"] = SDK.replace("export const TableauEventType=", extra + "\nexport const TableauEventType=")


def test_extra_fields_verified_and_final_isolated_context_discarded(tableau_site, tmp_path):
    base, state = tableau_site
    add_enrichment_fixture(state)
    data = run(base + "/views/Fixture/View", tmp_path / "out", discover_dialogs=False)
    paths = [p for p in data["paths"] if p["recipe"].get("command") == "access_scoped_domain"]
    extra = next(p for p in paths if p["recipe"]["arguments"]["field"] == "Extra Code")
    ambiguous = next(p for p in paths if p["recipe"]["arguments"]["field"] == "Ambiguous")
    assert extra["verification"] == "fresh_context_verified" and extra["details"]["single_summary_row"]
    assert ambiguous["outcome"] == "unresolved" and ambiguous["verification"] == "not_proven"
    assert "PRIVATE_EXTRA_SENTINEL" not in json.dumps(data)
    filters = [body for name, body in state["calls"] if name == "categorical-filter"]
    assert filters and all(f["type"] == "replace" for f in filters)
    assert all(p["evidence"]["context_closed"] for p in data["passes"])
    assert all(
        p["evidence"]["phases"][-1]["outcome"] == "skipped_final_context_disposal" for p in data["passes"]
    )


def test_identity_restored_before_another_worksheet_probe(tableau_site, tmp_path):
    base, state = tableau_site
    add_enrichment_fixture(state)
    state["sdk"] = state["sdk"].replace(
        "worksheets:[sheet]", "worksheets:[sheet,{...sheet,name:'Other Rows'}]"
    )
    data = run(base + "/views/Fixture/View", tmp_path / "out", discover_dialogs=False)
    assert data["status"] == "complete", data
    filters = [body["type"] for name, body in state["calls"] if name == "categorical-filter"]
    assert filters == ["replace", "all", "replace"] * 2
    for p in data["passes"]:
        cleanup = [x["outcome"] for x in p["evidence"]["phases"] if x["command"] == "access_restore_identity"]
        assert cleanup == ["ok", "skipped_final_context_disposal"]
        assert p["evidence"]["context_closed"]


def test_limited_counts_cannot_prove_single_row_lookup(tableau_site, tmp_path):
    base, state = tableau_site
    add_enrichment_fixture(state)
    state["mode"] = "limited"
    data = run(base + "/views/Fixture/View", tmp_path / "out", discover_dialogs=False)
    assert not any(p["recipe"].get("command") == "access_scoped_domain" for p in data["paths"])


@pytest.mark.parametrize("mode", ["missing_limit_flag", "exclude_filter", "identity_drift"])
def test_unproven_identity_never_claims_extra_field_access(tableau_site, tmp_path, mode):
    base, state = tableau_site
    add_enrichment_fixture(state)
    if mode == "missing_limit_flag":
        state["sdk"] = state["sdk"].replace(
            "isTotalRowCountLimited:d.limited", "isTotalRowCountLimited:undefined"
        )
    elif mode == "exclude_filter":
        state["sdk"] = state["sdk"].replace("isExcludeMode:false", "isExcludeMode:true")
    else:
        state["sdk"] = state["sdk"].replace(
            "(query.filters.Category||[]).map(v=>new Value(v))",
            "(query.filters.Category||[]).map(v=>new Value('wrong-identity'))",
        )
    data = run(base + "/views/Fixture/View", tmp_path / "out", discover_dialogs=False)
    assert not any(
        p["recipe"].get("command") == "access_scoped_domain" and p["outcome"] == "observed"
        for p in data["paths"]
    )


@pytest.mark.parametrize("value,confirmed", [("Northern region", True), ("unknown", False)])
def test_parameter_selection_verified_before_discovery(tableau_site, tmp_path, value, confirmed):
    base, state = tableau_site
    if not confirmed:
        state["sdk"] = SDK.replace(
            "query.parameters.Region=r.value??", "query.parameters.Region='north'; void "
        )
    data = run(
        base + "/views/Fixture/View",
        tmp_path / "out",
        discover_dialogs=False,
        probe_enrichment=False,
        tableau_parameters={"Region": value},
    )
    if confirmed:
        assert any(
            p["verification"] == "fresh_context_verified" and p["recipe"]["parameters"] == {"Region": value}
            for p in data["paths"]
        )
    else:
        assert not any(p["outcome"] == "observed" for p in data["paths"])
        assert "tableau:parameter_selection_unconfirmed" in data["deferred"]


def test_initial_parameters_avoid_redundant_state_change(tableau_site, tmp_path):
    base, state = tableau_site
    state["sdk"] = SDK.replace(
        " async connectedCallback(){",
        " async connectedCallback(){"
        "const parameter=this.querySelector('viz-parameter[name=Region]');"
        "if(parameter)query.parameters.Region=parameter.getAttribute('value');",
    )
    data = run(
        base + "/views/Fixture/View",
        tmp_path / "out",
        discover_dialogs=False,
        probe_enrichment=False,
        tableau_parameter_strategy="initial",
        tableau_parameters={"Region": "north"},
    )
    assert data["verified_paths"] > 0
    assert not any(name == "set-parameter-value" for name, _ in state["calls"])


@pytest.mark.parametrize("hidden", [False, True])
def test_tableau_actual_dialog_protocol_bounds_preview_and_never_exports(tableau_site, tmp_path, hidden):
    base, state = tableau_site

    def preview(body):
        result = model()
        if hidden and not body.get("includeExtra"):
            tab = result["viewDataDialogTabPresModel"]
            tab["underlyingDataTableColumns"][1]["isReferenced"] = False
            tab["viewDataTablePagePresModel"]["pageInfo"]["uColumnCount"] = 1
        return result

    state["metadata_commands"] = {
        "launch-hybrid-view-data-dialog": {
            "genViewDataDialogPresModel": {
                "viewDataDialogTableIdWithCaptionList": [
                    {"viewDataTableId": "", "viewDataTableCaption": "Summary", "isSummaryTable": True}
                ],
                "dataProviderPresModel": {"datasource": "source-1"},
                "isExportSupported": True,
            }
        },
        "get-view-data-dialog-tab-pres-model": preview,
    }
    method = """
 async displayDialogAsync(kind){
  if(kind==='export-data'){
   await call('launch-hybrid-view-data-dialog');
   const p=window.open('about:blank','view-data');
   p.document.write('<body><button data-tb-test-id="show-fields-btn">Show Fields</button><div data-tb-test-id="show-fields-list-id" role="listbox" aria-label="Search fields"><div aria-selected="HIDDEN_PLACEHOLDER" role="option" data-itemvalue="[source-1].[none:Extra:nk]" title="Extra">Extra</div></div>');
   p.document.querySelector('[role=option]').onclick=async function(){this.setAttribute('aria-selected','true');await call('get-view-data-dialog-tab-pres-model',{topN:100000,includeExtra:true})};
   await call('get-view-data-dialog-tab-pres-model',{topN:100000});
  }else{
   const d=document.createElement('div');d.setAttribute('role','dialog');d.innerHTML='<h2>Download Crosstab</h2><input type="radio" name="format" value="csv"><input type="radio" name="format" value="excel"><button title="Close dialog" onclick="this.parentNode.remove()">Close</button><button onclick="fetch(\\'/danger-dataset\\')">Download</button>';document.body.append(d);
  }
 }
"""
    state["sdk"] = (
        SDK.replace(
            " async connectedCallback(){",
            method.replace("HIDDEN_PLACEHOLDER", "false" if hidden else "true")
            + "\n async connectedCallback(){",
        )
        + "\nexport const TableauDialogType={ExportData:'export-data',ExportCrossTab:'export-cross-tab'};"
    )
    data = run(base + "/views/Fixture/View", tmp_path / "out", probe_enrichment=False)
    viewer = [p for p in data["paths"] if p["details"].get("scope") == "view_data_preview"]
    assert viewer and all(p["verification"] == "fresh_context_verified" for p in viewer), data
    assert any(f["name"] == "Extra" for p in viewer for f in p["fields"])
    requests = [body for name, body in state["calls"] if name == "get-view-data-dialog-tab-pres-model"]
    assert requests and all(body["topN"] == 1 for body in requests)
    if hidden:
        assert sum(bool(b.get("includeExtra")) for b in requests) == 2
    assert not any("/danger-dataset" in url for method, url in state["http_calls"])
    assert "PRIVATE_CELL_SENTINEL" not in json.dumps(data)
