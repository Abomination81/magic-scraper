"""Opt-in benchmark of the compact stdio interface. Prints metrics and run IDs, never source text."""

import argparse
import asyncio
from dataclasses import dataclass, field
import json
from pathlib import Path
import sys
import time
from urllib.parse import urlsplit

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


@dataclass(frozen=True)
class Case:
    name: str
    url: str
    fields: tuple[str, ...]
    minimum: int
    pages: int = 1
    options: dict = field(default_factory=dict)


PUBLIC = [
    Case(
        "world_bank",
        "https://api.worldbank.org/v2/country?format=json&per_page=20",
        ("id", "name", "/incomeLevel/value"),
        200,
        20,
    ),
    Case(
        "ecb",
        "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml",
        ("currency", "rate", "time"),
        20,
    ),
    Case("hacker_news", "https://news.ycombinator.com/", ("id", "title", "url"), 40, 2),
    Case("data_gov", "https://catalog.data.gov/dataset", ("usa-link_link", "usa-link"), 30, 2),
    Case(
        "uk_news",
        "https://www.gov.uk/search/news-and-communications",
        ("govuk-link--no-underline_link", "govuk-link--no-underline"),
        30,
        2,
    ),
    Case("uk_laws", "https://www.legislation.gov.uk/ukpga/data.feed", ("id", "Year", "Number"), 30, 2),
    Case("yc_sitemap", "https://www.ycombinator.com/companies/sitemap", ("loc",), 1000),
    Case(
        "nasa",
        "https://www.nasa.gov/news-release/",
        ("hds-content-item-heading_link", "hds-a11y-heading-22"),
        12,
        2,
    ),
]

BROWSER = [
    Case(
        "usgs",
        "https://earthquake.usgs.gov/earthquakes/map/",
        ("id", "/properties/place", "/properties/mag"),
        1,
        options={"render": "always"},
    ),
    Case(
        "nhl",
        "https://www.nhl.com/standings",
        ("/teamAbbrev/default", "/teamName/default", "gamesPlayed"),
        30,
        options={"render": "always", "allowed_hosts": ["wsr.nhle.com", "api-web.nhle.com"]},
    ),
    Case(
        "fda",
        "https://www.fda.gov/safety/recalls-market-withdrawals-safety-alerts",
        ("Company Name", "Date", "Product Description"),
        30,
        3,
    ),
]

SEARCH = Case(
    "usajobs",
    "https://www.usajobs.gov/Search/Results?k=engineer",
    ("DocumentID", "Title", "PositionURI"),
    15,
    options={"allowed_read_posts": ["https://www.usajobs.gov/Search/ExecuteSearch"]},
)


def verify(case, summary, rows):
    if len(rows) < case.minimum or len(rows) != summary["sections"]["records"]:
        return "unexpected_row_count"
    if any(any(r.get(k) is None or r[k] == "" for k in case.fields) for r in rows):
        return "empty_field"
    key = case.fields[0]
    ids = [r[key] if case.name != "fda" else tuple(r.values()) for r in rows]
    if len(set(ids)) != len(rows):
        return "duplicate_key"
    if case.name == "world_bank":
        meta = summary["pagination"]
        if len(rows) != meta["total"] or meta["pages"] != summary["pages"]:
            return "advertised_total_mismatch"
    elif summary["pages"] != case.pages:
        return "unexpected_page_count"
    if case.name == "usajobs" and any(
        urlsplit(r["PositionURI"]).path != "/job/" + str(r["DocumentID"]) for r in rows
    ):
        return "job_id_mismatch"
    if case.name == "uk_laws" and any(
        not r["id"].endswith("/" + r["Year"] + "/" + r["Number"]) for r in rows
    ):
        return "legislation_id_mismatch"
    if case.name == "data_gov" and any(not urlsplit(r[key]).path.startswith("/dataset/") for r in rows):
        return "non_dataset_link"
    if case.name == "yc_sitemap" and any(not urlsplit(r[key]).path.startswith("/companies/") for r in rows):
        return "non_company_path"
    if case.name == "ecb" and any(len(r["currency"]) != 3 or float(r["rate"]) <= 0 for r in rows):
        return "invalid_rate"
    return "pass"


async def benchmark(executable, cases):
    params = StdioServerParameters(command=str(executable), args=["--compact"])
    async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
        await client.initialize()

        async def call(name, **kw):
            reply = await client.call_tool(name, kw)
            if reply.isError or not isinstance(reply.structuredContent, dict):
                raise RuntimeError(name)
            return reply.structuredContent

        async def probe(case):
            report = {"case": case.name}
            start = time.monotonic()
            try:
                summary = await call("scrape", url=case.url, max_pages=case.pages, **case.options)
                report.update(
                    {k: summary.get(k) for k in ("run_id", "status", "stop", "pages", "requests", "warnings")}
                )
                expected = summary.get("sections", {}).get("records", 0)
                if not expected:
                    report["check"] = "no_records"
                    return report
                rows = []
                while len(rows) < expected:
                    part = await call(
                        "read_result",
                        run_id=summary["run_id"],
                        section="records",
                        fields=list(case.fields),
                        limit=100,
                        offset=len(rows),
                    )
                    if not part["rows"] or part["run_id"] != summary["run_id"] or part["total"] != expected:
                        raise ValueError("cursor")
                    rows.extend(part["rows"])
                    if part.get("next_offset", expected) != len(rows):
                        raise ValueError("cursor")
                report.update(rows=len(rows), check=verify(case, summary, rows))
            except Exception as exc:
                report["check"] = type(exc).__name__
            finally:
                report["seconds"] = round(time.monotonic() - start, 3)
            return report

        failed = 0
        for pos in range(0, len(cases), 3):
            for report in await asyncio.gather(*(probe(c) for c in cases[pos : pos + 3])):
                print(json.dumps(report), flush=True)
                failed += report["check"] != "pass"
        return int(bool(failed))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True, help="Run the public page cases")
    parser.add_argument("--browser", action="store_true", help="Also exercise interactive public pages")
    parser.add_argument(
        "--search", action="store_true", help="Also allow the exact public USAJOBS JSON search"
    )
    parser.add_argument("--server", type=Path, default=Path(sys.executable).with_name("magic-scraper-mcp"))
    args = parser.parse_args()
    selected = PUBLIC + (BROWSER if args.browser else []) + ([SEARCH] if args.search else [])
    raise SystemExit(asyncio.run(benchmark(args.server.absolute(), selected)))
