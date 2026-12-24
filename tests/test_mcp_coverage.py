"""Offline regression cases distilled from the compact MCP coverage checks."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest

from magic_scraper import keychain_results as store
from magic_scraper.keychain import find_tools, run_tool, read_result
from magic_scraper.page_batch import merge, pending_urls
from magic_scraper.page_extract import extract_page, selectors
from magic_scraper.page_tableau import page_control, website_links


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "ROOT", tmp_path / "runs")


def extract(body, mime="text/html", url="https://dataset.test/list", path=None):
    return extract_page(body, url, {"content-type": mime}, selectors("", {}, ""), path)


def test_series_keep_dates_and_block_truncation():
    data = dict(
        unix_seconds=[1, 2],
        production_types=[dict(name="wind", data=[0, None]), dict(name="solar", data=[2, 1])],
    )
    result = extract(json.dumps(data), "application/json")
    assert result.sections["records"] == [
        dict(unix_seconds=1, values={"solar": 2, "wind": 0}),
        dict(unix_seconds=2, values={"wind": None, "solar": 1}),
    ]
    data["production_types"][0]["data"].pop()
    with pytest.raises(ValueError, match="series_length_mismatch"):
        extract(json.dumps(data), "application/json")
    data = dict(base="EUR", rates={"2024-02-01": {"USD": 1}, "2024-01-01": {"USD": 2}})
    rows = extract(json.dumps(data), "application/json").sections["records"]
    assert rows[0] == dict(date="2024-01-01", base="EUR", rates={"USD": 2})


def test_cursor_escapes_and_stops():
    token = "next=+/&%"
    data = json.dumps(dict(hitCount=14, resultList={"result": [dict(id=1)]}, nextCursorMark=token))
    url = "https://dataset.test/list?query=energy&pageSize=1"
    page = extract(data, "application/json", url, "/resultList/result")
    assert parse_qs(urlsplit(page.next_url).query) == {
        "cursorMark": [token],
        "query": ["energy"],
        "pageSize": ["1"],
    }
    assert not extract(data, "application/json", page.next_url, "/resultList/result").next_url


def test_page_mismatch():
    data = json.dumps(dict(results=[{"id": 1}], meta={"page": 1, "per_page": 1, "count": 3}))
    page = extract(data, "application/json", "https://dataset.test/items?page=2")
    assert not page.next_url and "page_number_mismatch" in page.warnings


def test_registry_xml_preserves_record_and_references():
    data = '<registry xmlns="urn:test"><registry id="text"><record><name>example</name><file>text/example</file><xref data="abc"/><xref data="def"/></record></registry></registry>'
    assert extract(data, "application/xml").sections["records"] == [
        dict(registry="text", name="example", file="text/example", references=["abc", "def"])
    ]


def test_disjoint_unnamed_tables_keep_source_and_avoid_unrelated_merges():
    def table(id):
        return f'<table><tr><th>Item</th><th>Code</th><th>Type</th><th>Size</th></tr><tr><td><a href="/{id}">Row</a></td><td>01</td><td>A</td><td>1</td></tr></table>'

    data = extract(table(1) + table(2)).sections
    assert [r["_table_section"] for r in data["records"]] == ["table_1", "table_2"]
    assert data["records"][1]["Item_link"] == "https://dataset.test/2"
    assert "combined_tables" not in extract(table(1) + table(1)).sections


def test_td_headers():
    p = extract("""<table><tr><td colspan=2>Dates</td><td>Span</td></tr><tr><td>Start</td><td>End</td><td>Days</td></tr>
    <tr><td>Monday</td><td>Thursday</td><td>3</td></tr><tr><td>Friday</td><td>Sunday</td><td>2</td></tr></table>""")
    assert p.sections["records"][0] == {
        "Dates / Start": "Monday",
        "Dates / End": "Thursday",
        "Span / Days": "3",
    }


def test_bold_td_header_and_link_without_web_form():
    page = extract("""<table><tr><td><b>File Number</b></td><td><strong>Entity Name</strong></td></tr>
        <tr><td>001</td><td><a href="/one">Oak</a></td></tr>
        <tr><td>002</td><td><a href="/two">Birch</a></td></tr></table>""")
    assert page.sections["records"] == [
        {"File Number": "001", "Entity Name": "Oak", "Entity Name_link": "https://dataset.test/one"},
        {"File Number": "002", "Entity Name": "Birch", "Entity Name_link": "https://dataset.test/two"},
    ]
    data = extract("""<table><tr><td><b>1</b></td><td><b>A</b></td></tr>
        <tr><td>2</td><td>B</td></tr><tr><td>3</td><td>C</td></tr></table>""")
    assert len(data.sections["records"]) == 3
    names = extract("""<table><tr><td><b>Oak</b></td><td><b>Portland</b></td></tr>
        <tr><td>Birch</td><td>Seattle</td></tr><tr><td>Ash</td><td>Boston</td></tr></table>""")
    assert len(names.sections["records"]) == 3


def test_tableau_requires_all_indicators_and_checks_links():
    state = {"parameters": [dict(name="Page", current={"native": 2})]}
    rows = [
        {"AGG(PageNo)": 2, "AGG(PageCount)": 4, "Website": "example.org"},
        {"AGG(PageNo)": "2", "AGG(PageCount)": 4, "Website": "javascript:alert(0)"},
    ]
    assert page_control(state, rows) == dict(parameter="Page", page=2, pages=4)
    assert len(website_links(rows)) == 1 and rows[0]["Website_url"] == "https://example.org/"
    assert page_control({"parameters": []}, rows) == {}
    rows[1]["AGG(PageNo)"] = 1
    with pytest.raises(ValueError, match="indicators_changed"):
        page_control(state, rows)


async def test_webforms_surfaces_and_details(tmp_path):
    path = tmp_path / "registry.html"

    async def parse(fragment):
        path.write_text(
            '<html><form method="post"><input type="hidden" name="__VIEWSTATE" value="fixture-ignored">'
            + fragment
            + "</form></html>"
        )
        saved = await run_tool(
            "extract_saved_html", {"html_file": str(path), "source_url": "https://registry.test/"}
        )
        assert saved["requests"] == 0
        for section in saved["sections"]:
            assert "fixture-ignored" not in str((await read_result(saved["run_id"], section))["rows"])
        return saved

    empty = await parse('<input type=text id=search><table id="tblResults"></table>')
    assert empty["status"] == "no_match" and "records" not in empty["sections"]
    result = await parse("""<table id="tblResults"><tr><td><b>File Number</b></td><td><b>Entity Name</b></td></tr>
    <tr><td>1</td><td><a href="/one">Example</a></td></tr><tr><td>2</td><td><a href="javascript:__doPostBack()">Sample</a></td></tr></table>""")
    records = (await read_result(result["run_id"], "records"))["rows"]
    assert records[0]["Entity Name_link"] == "https://registry.test/one"
    assert (
        "Entity Name_link" not in records[1] and "detail_requires_browser_interaction" in result["warnings"]
    )
    detail = await parse(
        '<table><tr><td>Entity Name:</td><td>Example</td><td>File Number:</td><td>001</td></tr></table><a href="/history">History</a>'
    )
    assert detail["method"] == "registry_details" and detail["sections"]["links"] == 1
    assert (await read_result(detail["run_id"], "records"))["rows"][0]["File Number"] == "001"


async def test_audit_explicit_identity_and_changes():
    def saved(rows):
        path = store.start_run()
        return store.save_index(path, {}, store.write_sections(path, {"records": rows}))["run_id"]

    ids = [
        saved([{"data": {"id": 1}, "value": "a"}]),
        saved([{"data": {"id": 1}, "value": "b"}, {"data": {"id": 2}}]),
    ]
    args = dict(run_ids=ids, keys=["/data/id"], expected_total=2)
    out = await run_tool("audit_saved_records", args)
    assert out["status"] == "partial" and out["count_matches"] and out["changed_duplicates"] == 1
    assert (await read_result(out["run_id"], "records"))["rows"][0]["value"] == "a"
    assert (await run_tool("audit_saved_records", dict(args, keys=["absent"])))["status"] == "failed"


async def test_challenge_retry_filters():
    assert (await find_tools("captcha"))["matches"][0]["name"] == "prepare_access_profile"

    def blocked(host, stop):
        return {"url": "https://" + host + "/", "stop": stop, "status": "failed"}

    out = merge(
        [
            blocked("a.test", "challenge"),
            blocked("b.test", "robots_disallow"),
            blocked("c.test", "rate_limited"),
        ],
        {},
        {},
    )
    assert out["pending_hosts"] == {"a.test": 1, "c.test": 1}
    assert pending_urls(out["run_id"], 0, 10, "a.test")[0] == ["https://a.test/"]
    assert pending_urls(out["run_id"], 0, 10, "b.test")[0] == []


def test_interstitial_title_not_article():
    from magic_scraper.transport import classify

    for text in ["Making sure you're not a bot!", "Making sure you&#39;re not a bot!"]:
        assert classify(200, f"<title>{text}</title>", "text/html") == "challenge"
        assert classify(200, f"<title>Docs</title><p>{text}</p>", "text/html") == "accessible"


def test_fixed_width_requires_consistent_gaps():
    text = "ID   CITY       VALUE\n---- ---------- -----\n002  New York   -112\n003             012"
    result = extract(text, "text/plain")
    assert result.sections["records"] == [
        dict(ID="002", CITY="New York", VALUE="-112"),
        dict(ID="003", CITY="", VALUE="012"),
    ]
    assert result.sections["text"] == text.splitlines()
    assert "records" not in extract(text + "\n0005xNew York   -110", "text/plain").sections
