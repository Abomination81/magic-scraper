"""Tests for default compact MCP entrypoint, direct file URLs, SPA dataset promotion, and JSON/CSV export."""

from __future__ import annotations

import csv
from datetime import datetime
import gzip
from io import BytesIO
import json
from pathlib import Path
import sys

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq
import pymupdf
import pytest

from magic_scraper import keychain_results as store
from magic_scraper.keychain import read_result, scrape
from magic_scraper.mcp import parse_mcp_args
from magic_scraper.models import DiscoveryRequest
from magic_scraper.page_extract import extract_page, selectors
from magic_scraper.page_scrape import scrape_pages
from magic_scraper.page_sources import contextual_array, network_datasets
from magic_scraper.transport import Transport


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "ROOT", tmp_path / "runs")


def _make_parquet_bytes() -> bytes:
    table = pa.table(
        {
            "id": [1, 2],
            "city": ["Austin", "Denver"],
            "meta": [{"tier": "gold"}, {"tier": "silver"}],
        }
    )
    buf = BytesIO()
    pq.write_table(table, buf)
    return buf.getvalue()


def _make_xlsx_bytes() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Revenue"
    ws.append(["Quarter", "Amount"])
    ws.append(["Q1", "1200"])
    ws.append(["Q2", "1450"])
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _make_pdf_bytes(*, password: str = "") -> bytes:
    doc = pymupdf.open()
    doc.set_metadata({"title": "Regional Metrics"})
    for page_no, rows in enumerate(
        [
            [("State", "Score"), ("Ohio", "91"), ("Nevada", "88")],
            [("State", "Score"), ("Maine", "94")],
        ],
        start=1,
    ):
        page = doc.new_page(width=500, height=400)
        page.insert_text((40, 35), f"Summary Page {page_no}")
        top = 60
        col_widths = (140, 100)
        row_h = 24
        for r_idx, row in enumerate(rows):
            y0, y1 = top + r_idx * row_h, top + (r_idx + 1) * row_h
            x = 40
            for c_idx, cell in enumerate(row):
                w = col_widths[c_idx]
                rect = pymupdf.Rect(x, y0, x + w, y1)
                page.draw_rect(rect)
                page.insert_text((x + 6, y0 + 16), cell)
                x += w
        if page_no == 1:
            page.insert_link(
                {
                    "kind": pymupdf.LINK_URI,
                    "from": pymupdf.Rect(40, 20, 180, 40),
                    "uri": "https://files.test/details?api_key=secret123",
                }
            )
    if password:
        return doc.tobytes(
            encryption=pymupdf.PDF_ENCRYPT_AES_256,
            owner_pw=password,
            user_pw=password,
        )
    return doc.tobytes()


async def _mock_scrape(handler, url: str, **kwargs):
    policy = DiscoveryRequest(url=url, allow_private=True, delay=0, max_pages=4)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await scrape_pages(policy, transport=Transport(policy, client=client), **kwargs)


def test_mcp_cli_defaults_to_compact_and_supports_full():
    assert not parse_mcp_args([]).full
    assert not parse_mcp_args(["--compact"]).full
    assert parse_mcp_args(["--full"]).full
    with pytest.raises(SystemExit):
        parse_mcp_args(["--compact", "--full"])


async def test_mcp_stdio_default_is_compact_and_full_flag_exposes_specialists():
    default_params = StdioServerParameters(command=sys.executable, args=["-m", "magic_scraper.mcp"])
    async with stdio_client(default_params) as (r, w), ClientSession(r, w) as session:
        await session.initialize()
        tools = {t.name for t in (await session.list_tools()).tools}
        assert tools == {
            "scrape",
            "scrape_batch",
            "read_result",
            "collect_site",
            "collection_job",
            "find_tools",
            "run_tool",
        }

        catalog = await session.call_tool("find_tools", {})
        specialists = set(catalog.structuredContent["available"])

    example = Path(__file__).resolve().parents[1] / "examples" / "mcp-v3.json"
    full_args = json.loads(example.read_text())["mcpServers"]["magic-scraper-v3"]["args"]
    full_params = StdioServerParameters(command=sys.executable, args=["-m", "magic_scraper.mcp", *full_args])
    async with stdio_client(full_params) as (r, w), ClientSession(r, w) as session:
        await session.initialize()
        full_tools = {t.name for t in (await session.list_tools()).tools}
        assert full_tools == specialists
        assert "extract_parquet_files" in full_tools
        assert "prepare_access_profile" in full_tools


async def test_direct_file_urls_extract_inline_with_magic_byte_validation():
    parquet_bytes = _make_parquet_bytes()
    xlsx_bytes = _make_xlsx_bytes()
    pdf_bytes = _make_pdf_bytes()
    locked_pdf = _make_pdf_bytes(password="topsecret")
    gz_csv = gzip.compress(b"code,label\nA1,Alpha\nB2,Beta\n")
    jsonl_bytes = b'{"event":"open","count":3}\n{"event":"close","count":5}\n'

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/robots.txt":
            return httpx.Response(404)
        if path == "/metrics.parquet":
            return httpx.Response(
                200, content=parquet_bytes, headers={"content-type": "application/octet-stream"}
            )
        if path == "/download":
            return httpx.Response(
                200, content=xlsx_bytes, headers={"content-type": "application/octet-stream"}
            )
        if path == "/report.pdf":
            return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
        if path == "/locked.pdf":
            return httpx.Response(200, content=locked_pdf, headers={"content-type": "application/pdf"})
        if path == "/challenge.pdf":
            return httpx.Response(
                200,
                text='<html><title>Just a moment</title><script src="/cf_chl"></script></html>',
                headers={"content-type": "text/html"},
            )
        if path == "/archive.csv.gz":
            return httpx.Response(200, content=gz_csv, headers={"content-type": "application/gzip"})
        if path == "/export":
            return httpx.Response(
                200,
                content=jsonl_bytes,
                headers={
                    "content-type": "application/octet-stream",
                    "content-disposition": 'attachment; filename="events.jsonl"',
                },
            )
        if path in ("/spoof.parquet", "/spoof.pdf", "/spoof.xlsx"):
            return httpx.Response(
                200, content=b"NOT_VALID_BINARY_MAGIC", headers={"content-type": "application/octet-stream"}
            )
        return httpx.Response(404)

    pq_res = await _mock_scrape(handler, "https://files.test/metrics.parquet")
    assert pq_res["status"] == "ok" and pq_res["kind"] == "parquet"
    assert pq_res["preview"]["records"] == [
        {"id": 1, "city": "Austin", "meta": {"tier": "gold"}},
        {"id": 2, "city": "Denver", "meta": {"tier": "silver"}},
    ]

    xlsx_res = await _mock_scrape(handler, "https://files.test/download?id=7")
    assert xlsx_res["status"] == "ok" and xlsx_res["kind"] == "xlsx"
    assert xlsx_res["preview"]["records"] == [
        {"Quarter": "Q1", "Amount": "1200"},
        {"Quarter": "Q2", "Amount": "1450"},
    ]

    pdf_res = await _mock_scrape(handler, "https://files.test/report.pdf")
    assert pdf_res["status"] == "ok" and pdf_res["kind"] == "pdf"
    assert pdf_res["title"] == "Regional Metrics"
    assert pdf_res["preview"]["records"] == [
        {"State": "Ohio", "Score": "91"},
        {"State": "Nevada", "Score": "88"},
        {"State": "Maine", "Score": "94"},
    ]
    assert "secret123" not in json.dumps(pdf_res)

    gz_res = await _mock_scrape(handler, "https://files.test/archive.csv.gz")
    assert gz_res["status"] == "ok" and gz_res["kind"] == "csv"
    assert gz_res["preview"]["records"] == [
        {"code": "A1", "label": "Alpha"},
        {"code": "B2", "label": "Beta"},
    ]

    jsonl_res = await _mock_scrape(handler, "https://files.test/export")
    assert jsonl_res["status"] == "ok" and jsonl_res["kind"] == "jsonl"
    assert jsonl_res["preview"]["records"] == [
        {"event": "open", "count": 3},
        {"event": "close", "count": 5},
    ]

    locked_res = await _mock_scrape(handler, "https://files.test/locked.pdf")
    assert locked_res["stop"] == "authentication_required"

    chal_res = await _mock_scrape(handler, "https://files.test/challenge.pdf")
    assert chal_res["stop"] == "challenge"

    for spoofed in ("/spoof.parquet", "/spoof.pdf", "/spoof.xlsx"):
        bad = await _mock_scrape(handler, f"https://files.test{spoofed}")
        assert bad["stop"] == "invalid_source_or_selection", spoofed


def test_spa_dataset_auto_promotion_and_nested_wrapper_extraction():
    graphql_payload = {
        "data": {
            "facets": [{"key": "color", "count": 12}],
            "products": [
                {"id": "p1", "title": "Router", "price": 129, "inStock": True},
                {"id": "p2", "title": "Switch", "price": 89, "inStock": True},
            ],
        }
    }
    path, rows = contextual_array(graphql_payload, "https://shop.test/catalog")
    assert path == "/data/products" and len(rows) == 2

    page = extract_page(
        "<html><head><title>Dashboard</title></head><body>"
        "<p>" + ("Static hero description text. " * 8) + "</p>"
        '<div id="root"></div><script src="/app.js"></script></body></html>',
        "https://app.test/dashboard",
        {"content-type": "text/html"},
        selectors("", {}, ""),
    )
    assert page.needs_browser and "records" not in page.sections

    nav_rows = [{"label": "Home"}, {"label": "Pricing"}]
    data_rows = [
        {"id": 101, "company": "Acme", "arr": 50000, "region": "US"},
        {"id": 102, "company": "Globex", "arr": 75000, "region": "EU"},
        {"id": 103, "company": "Initech", "arr": 62000, "region": "US"},
    ]
    responses = [
        {"url": "https://app.test/api/nav", "method": "GET", "row_path": "/nav", "rows": 2, "offset": 0},
        {
            "url": "https://app.test/api/v1/accounts",
            "method": "GET",
            "row_path": "/data/items",
            "has_next": True,
            "rows": 3,
            "offset": 2,
        },
    ]
    network_datasets(page, "https://app.test/dashboard", responses, nav_rows + data_rows)
    assert page.method == "browser_json"
    assert page.sections["records"] == data_rows
    assert responses[1]["selected"] is True
    assert page.sections["response_1"] == nav_rows
    assert "multiple_network_datasets" not in page.warnings


async def test_one_step_json_and_csv_export_and_path_security(tmp_path, monkeypatch):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": 1,
                        "name": "Alpha",
                        "detail": {"city": "Boston", "delta": -15},
                        "url": "https://api.test/item/1?token=supersecret",
                    },
                    {
                        "id": 2,
                        "name": "Beta",
                        "detail": {"city": "Miami", "delta": 40},
                        "tags": ["fast", "clean"],
                    },
                ]
            },
        )

    scraped = await _mock_scrape(handler, "https://api.test/items")
    run_id = scraped["run_id"]

    out_dir = tmp_path / "exports"
    exported_reply = await read_result(run_id, output_dir=str(out_dir), out_prefix="inventory")
    receipt = exported_reply["exported"]
    assert receipt["rows"] == 2 and receipt["section"] == "records"

    parsed_ts = datetime.fromisoformat(receipt["fetched_at"])
    assert parsed_ts.tzinfo is not None

    json_file = Path(receipt["json_path"])
    csv_file = Path(receipt["csv_path"])
    folder = Path(receipt["export_dir"])
    assert folder.parent == out_dir.resolve()
    assert json_file.parent == csv_file.parent == folder
    assert folder.name == json_file.stem == csv_file.stem
    assert json_file.name.startswith("inventory_") and json_file.suffix == ".json"
    assert csv_file.name.startswith("inventory_") and csv_file.suffix == ".csv"

    saved_json = json.loads(json_file.read_text(encoding="utf-8"))
    assert saved_json["row_count"] == 2
    assert saved_json["fetched_at"] == receipt["fetched_at"]
    assert "supersecret" not in json_file.read_text(encoding="utf-8")
    assert "supersecret" not in csv_file.read_text(encoding="utf-8")

    with csv_file.open(encoding="utf-8", newline="") as handle:
        csv_rows = list(csv.DictReader(handle))
    assert len(csv_rows) == 2
    assert csv_rows[0]["detail.city"] == "Boston"
    assert csv_rows[0]["detail.delta"] == "-15"
    assert csv_rows[1]["tags"] == '["fast","clean"]'
    assert csv_rows[0]["fetched_at"] == receipt["fetched_at"]

    monkeypatch.chdir(tmp_path)
    default_dir_reply = await read_result(run_id, out_prefix="auto_data")
    assert Path(default_dir_reply["exported"]["export_dir"]).parent == (tmp_path / "data").resolve()

    for bad_prefix in ("../escape", "nested/path", ".hidden", "bad\x00name"):
        with pytest.raises(ValueError):
            await scrape("https://api.test/items", out_prefix=bad_prefix)

    link_dir = tmp_path / "linked_out"
    link_dir.symlink_to(out_dir)
    with pytest.raises(ValueError):
        await read_result(run_id, output_dir=str(link_dir), out_prefix="blocked")


async def test_repeated_exports_keep_distinct_files(tmp_path, monkeypatch):
    from magic_scraper import page_export

    class FixedTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 20, tzinfo=tz)

    monkeypatch.setattr(page_export, "datetime", FixedTime)
    path = store.start_run()
    sections = store.write_sections(path, {"records": [{"id": 1}], "text": ["first"], "links": ["second"]})
    store.save_index(path, {}, sections)
    receipts = [
        (await read_result(path.name, section, output_dir=str(tmp_path), out_prefix="same"))["exported"]
        for section in sections
    ]
    for field in ("json_path", "csv_path"):
        assert len({item[field] for item in receipts}) == len(sections)
    for item in receipts:
        assert json.loads(Path(item["json_path"]).read_text())["section"] == item["section"]
