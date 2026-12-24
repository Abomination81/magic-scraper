# ruff: noqa: F811
"""Fresh-context access discovery, exercised against real browser/HTTP fixtures."""

import asyncio
import json
from pathlib import Path


from magic_scraper.access_paths import discover_access, verify_paths, make_path
from magic_scraper.access_spec import AccessDiscoveryRequest
from test_explore import ui_site  # noqa: F401
from test_tableau import tableau_site, SDK  # noqa: F401


def spec(url, **kwargs):
    kwargs.setdefault("probe_enrichment", False)
    kwargs.setdefault("discover_dialogs", False)
    return AccessDiscoveryRequest(
        url=url,
        browser="chromium",
        allow_private=True,
        respect_robots=False,
        delay=0,
        max_seconds=60,
        max_pages=3,
        max_actions=5,
        max_states=5,
        **kwargs,
    )


def report(result):
    return json.loads(Path(result["report"]).read_text())


def test_automatic_api_path_fresh_context(ui_site, tmp_path):
    base, hits, _ = ui_site
    result = asyncio.run(discover_access(spec(base + "/tabs"), tmp_path / "out"))
    data = report(result)
    paths = [p for p in data["paths"] if p["recipe"].get("endpoint", "").endswith("/api/tab-rows")]
    assert paths and any(p["verification"] == "fresh_context_verified" for p in paths), data
    assert any(s["selector"] == "#two" for p in paths for s in p["recipe"].get("steps", []))
    assert hits["/api/tab-rows"] >= 2
    assert len(data["passes"]) == 2
    assert "fixture 0" not in json.dumps(data)
    assert {p.name for p in (tmp_path / "out").iterdir()} == {
        "access-map.json",
        "access-recipes.json",
        "evidence-manifest.json",
    }


def test_graphql_path_and_write_exclusion(ui_site, tmp_path):
    base, _, posts = ui_site
    data = report(asyncio.run(discover_access(spec(base + "/graphql"), tmp_path / "out")))
    assert any(
        p["recipe"]["method"] == "POST" and p["verification"] == "fresh_context_verified"
        for p in data["paths"]
    ), data
    assert posts and all("mutation Delete" not in body for _, body in posts)
    assert "post record" not in json.dumps(data)


def test_tableau_discovery_and_schema_only_fields(tableau_site, tmp_path):
    base, state = tableau_site
    state["sdk"] = SDK.replace(
        "const ds={",
        "const ds={fields:[{id:'Name',name:'Name',dataType:'string'},{id:'Hidden',name:'Hidden',dataType:'string'}],",
    )
    data = report(asyncio.run(discover_access(spec(base + "/views/Fixture/View"), tmp_path / "out")))
    verified = [
        p
        for p in data["paths"]
        if p["verification"] == "fresh_context_verified" and p["recipe"]["command"] == "access_reader"
    ]
    assert {p["recipe"]["arguments"]["mode"] for p in verified} == {"summary", "underlying", "logical"}, data
    assert all(p["details"]["probe_rows"] == 1 for p in verified)
    hidden = [f for f in data["fields"] if f["field"]["name"] == "Hidden"]
    assert hidden and all(not f["verified_paths"] for f in hidden)
    assert state["releases"] == 6
    assert "Name 00000" not in json.dumps(data)
    assert "fixture-session" not in json.dumps(data)
    assert all(not p["evidence"]["cleanup"] for p in data["passes"])


def test_tableau_permissions_are_paths_not_global_failure(tableau_site, tmp_path):
    base, state = tableau_site
    state["deny_underlying"] = True
    data = report(asyncio.run(discover_access(spec(base + "/views/Fixture/View"), tmp_path / "out")))
    assert any(p["verification"] == "fresh_context_verified" for p in data["paths"])
    assert any(
        p["outcome"] == "permission_required" and p["verification"] == "not_proven" for p in data["paths"]
    )


def test_verification_rejects_error_drift_and_declaration():
    def path(fields, outcome="observed"):
        return make_path(
            "https://example.com",
            "browser",
            "GET",
            {"endpoint": "/api"},
            [{"id": f, "name": f, "type": "string"} for f in fields],
            outcome=outcome,
        )

    assert verify_paths([path(["name"])], [path(["id"])])[0]["verification"] == "schema_changed"
    assert verify_paths([path(["name"])], [path(["name"], "unresolved")])[0]["verification"] == "not_proven"
    assert (
        verify_paths([path(["name"], "advertised")], [path(["name"], "advertised")])[0]["verification"]
        == "not_proven"
    )
    assert verify_paths([path(["name"])], [])[0]["verification"] == "not_rediscovered"


def test_cli_and_mcp_contract():
    from magic_scraper.cli import parser
    from magic_scraper.mcp import mcp

    args = parser().parse_args(["discover-access", "https://example.com", "--out", "output"])
    assert args.url == "https://example.com"
    names = [t.name for t in asyncio.run(mcp.list_tools())]
    assert "discover_access_paths" in names


def test_embedded_tableau_is_discovered_without_supplied_workbook(tableau_site, tmp_path):
    base, state = tableau_site
    state["catalog"] = '<iframe src="/views/Fixture/View"></iframe>'
    data = report(asyncio.run(discover_access(spec(base + "/catalog"), tmp_path / "out")))
    assert any(
        p["recipe"]["adapter"] == "tableau" and p["verification"] == "fresh_context_verified"
        for p in data["paths"]
    ), data
    assert {p["adapter"] for p in data["passes"]} == {"browser", "tableau"}


def test_new_tableau_contexts_regenerate_runtime_ids(tableau_site, tmp_path):
    base, state = tableau_site
    state["sdk"] = SDK.replace(
        "sessions/fixture-session/commands", "sessions/'+crypto.randomUUID()+'/commands"
    )
    data = report(asyncio.run(discover_access(spec(base + "/views/Fixture/View"), tmp_path / "out")))
    urls = [url for method, url in state["http_calls"] if method == "POST" and "/commands/" in url]
    handles = {url.split("/sessions/")[1].split("/")[0] for url in urls}
    assert len(handles) == 2, urls
    assert all(handle not in json.dumps(data) for handle in handles)
    assert any(p["verification"] == "fresh_context_verified" for p in data["paths"])


def test_field_identity_preserves_sources_and_links_encoded_columns():
    from magic_scraper.access_paths import field_index

    schema = make_path(
        "https://example.com",
        "tableau",
        "SDK",
        {"source": "one"},
        [{"id": "Name", "name": "Name", "type": "string"}],
    )
    reader = make_path(
        "https://example.com",
        "tableau",
        "SDK",
        {"worksheet": "Rows"},
        [{"id": "[one].[none:Name:nk]", "name": "Name", "type": "string"}],
    )
    reader["verification"] = "fresh_context_verified"
    other = make_path("https://example.com", "tableau", "SDK", {"source": "two"}, schema["fields"])
    fields = field_index([schema, reader, other])
    assert len(fields) == 2
    assert len(next(f for f in fields if f["scope"]["source"] == "one")["verified_paths"]) == 1
    assert not next(f for f in fields if f["scope"]["source"] == "two")["verified_paths"]


def test_domain_access_is_not_entity_row_access(tableau_site, tmp_path):
    base, _ = tableau_site
    data = report(asyncio.run(discover_access(spec(base + "/views/Fixture/View"), tmp_path / "out")))
    domains = [p for p in data["paths"] if p["recipe"]["command"] == "access_domain"]
    assert domains and all(p["verification"] == "fresh_context_verified" for p in domains)
    assert all(p["details"]["domain_size"] == 2 for p in domains)
    assert all(p["details"]["entity_rows_available"] is False for p in domains)
    assert '"even"' not in json.dumps(data) and '"odd"' not in json.dumps(data)


def test_vds_headers_and_metadata_are_not_query_proof(tableau_site, tmp_path):
    base, state = tableau_site
    setup = """
const actualFetch=globalThis.fetch;
globalThis.fetch=(url,options)=>{
 if(url==='/api/v1/vizql-data-service/read-metadata'){
   if(options.headers['X-Session-Id']!=='PRIVATE_HANDLE'||options.headers['Global-Session-Header']!=='PRIVATE_GLOBAL')throw Error('bad headers');
   if(!JSON.parse(options.body).includeHiddenFields)throw Error('missing metadata option');
   return Promise.resolve(new Response(JSON.stringify({data:[{fieldName:'HiddenId',fieldCaption:'Hidden ID',dataType:'STRING',hidden:true}]}),{status:200}));
 }return actualFetch(url,options);
};
"""
    state["sdk"] = setup + SDK.replace(
        " async connectedCallback(){",
        " getVizQLDataServiceSessionInfo(){return {vizqlServerSessionId:'PRIVATE_HANDLE',globalSessionHeader:'PRIVATE_GLOBAL'}}\n async connectedCallback(){",
    )
    data = report(asyncio.run(discover_access(spec(base + "/views/Fixture/View"), tmp_path / "out")))
    vds = next(p for p in data["paths"] if p["recipe"]["command"] == "access_vds")
    assert vds["outcome"] == "advertised" and vds["verification"] == "not_proven", vds
    assert vds["fields"][0]["id"] == "HiddenId" and vds["fields"][0]["hidden"]
    assert "PRIVATE_HANDLE" not in json.dumps(data) and "PRIVATE_GLOBAL" not in json.dumps(data)


def test_disabled_verification_and_domain_bound(tableau_site, tmp_path):
    base, _ = tableau_site
    data = report(
        asyncio.run(
            discover_access(
                spec(base + "/views/Fixture/View", verify_fresh=False, max_domain_probes=0), tmp_path / "out"
            )
        )
    )
    assert len(data["passes"]) == 1 and not data["verified_paths"]
    assert data["status"] == "partial" and "filter_domain_probe_limit" in data["deferred"]


def test_non_tableau_views_route_falls_back(ui_site, tmp_path, monkeypatch):
    from test_explore import PAGES

    base, _, _ = ui_site
    monkeypatch.setitem(PAGES, "/views/ordinary/catalog", PAGES["/tabs"])
    data = report(
        asyncio.run(discover_access(spec(base + "/views/ordinary/catalog", max_targets=1), tmp_path / "out"))
    )
    assert any(
        p["recipe"]["adapter"] == "browser" and p["verification"] == "fresh_context_verified"
        for p in data["paths"]
    ), data


def test_http_200_error_never_becomes_verified_contract(monkeypatch):
    from magic_scraper.access_paths import MetadataBranch
    from magic_scraper.explore import Branch

    async def existing_capture(self, response, record):
        record["operation_id"] = "operation"

    monkeypatch.setattr(Branch, "collect", existing_capture)

    class Response:
        status = 200

        def __init__(self, value):
            self.value = value

        async def json(self):
            return self.value

    async def run():
        collector = object.__new__(MetadataBranch)
        for value in (
            {"error": "denied"},
            {"errors": [{"message": "denied"}]},
            {"errorCode": "401002"},
            {"status": "error", "message": "denied"},
        ):
            record = {}
            await collector.collect(Response(value), record)
            assert "access_contract" not in record

    asyncio.run(run())


def test_direct_json_table_has_reusable_access_path(ui_site, tmp_path):
    base, _, _ = ui_site
    data = report(asyncio.run(discover_access(spec(base + "/api/direct"), tmp_path / "out")))
    assert any(
        p["recipe"].get("row_path") == "$.items" and p["verification"] == "fresh_context_verified"
        for p in data["paths"]
    ), data
    assert "fixture 0" not in json.dumps(data)
