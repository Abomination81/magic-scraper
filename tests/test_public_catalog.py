"""Record quality and bounded pagination for independent public catalogs."""

import json
from urllib.parse import parse_qs, urlsplit
import pytest

from magic_scraper.keychain import find_tools, run_tool, read_result
from magic_scraper import keychain_results as store
from magic_scraper.public_catalog import CatalogRequest, catalog_rows, source_checks
from magic_scraper.page_extract import extract_page, selectors


def bookquery(**options):
    return CatalogRequest(catalog="internet_archive", subject="Astronomy", **options)


def journalquery(**options):
    return CatalogRequest(catalog="crossref", issn="0730-0301", year=2024, volume="43", **options)


def test_journal_boundary_dates_and_volume():
    q = journalquery()
    url, path = q.source()
    assert path == "/message/items"
    assert parse_qs(urlsplit(url).query)["filter"] == ["from-pub-date:2023-01-01,until-pub-date:2025-12-31"]
    row = {
        "title": ["First"],
        "ISSN": [q.issn],
        "published": {"date-parts": [[2023]]},
        "volume": "43",
        "DOI": "10.123/a",
    }
    records, counts = catalog_rows(
        q, [row, dict(row, volume="44"), dict(row, ISSN=["1234-1234"]), dict(row, title=["Changed"])]
    )
    assert (
        len(records) == 1 and records[0]["title"] == "First" and records[0]["published"] == row["published"]
    )
    assert counts == dict(excluded_other_volumes=1, invalid=1, repeated_ids=1, conflicts=1)


def test_book_grouping_keeps_edition_provenance():
    a = {"identifier": "a", "openlibrary_work": "OL123W", "title": "Stars"}
    b = dict(a, identifier="b", openlibrary_work=["OL123W", "OL456W"])
    result, stats = catalog_rows(
        bookquery(), [a, b, dict(a, identifier=".."), dict(a, openlibrary_work="invalid")]
    )
    assert [record["archive_ids"] for record in result] == [["a", "b"], ["b"]]
    assert stats["invalid"] == 2 and stats["repeated_ids"] == 1


@pytest.mark.parametrize("start,advance", [(0, True), (1000, False), (3, False)])
def test_catalog_pagination_follows_actual_offset(start, advance):
    url, path = bookquery().source()
    data = json.dumps(
        {"response": {"start": start, "numFound": 2200, "docs": [{"id": n} for n in range(1000)]}}
    )
    p = extract_page(data, url, {"content-type": "application/json"}, selectors("", {}, ""), path)
    if advance:
        query = parse_qs(urlsplit(p.next_url).query)
        assert query["page"] == ["2"] and len(query["fl[]"]) == 6 and query["sort[]"] == ["identifier asc"]
    else:
        assert not p.next_url and "page_number_mismatch" in p.warnings


def test_source_overlap_is_distinct_from_book_editions():
    r = [{"identifier": "a"}, {"identifier": "a"}]
    pages = [{"offset": 0, "total": 2, "rows": 2}]
    assert source_checks(bookquery(), r, pages) == ["overlapping_source_ids"]
    r[1]["identifier"] = "b"
    assert not source_checks(bookquery(), r, pages)
    assert "catalog_page_counts_unverified" in source_checks(bookquery(), r, [dict(pages[0], total=5)])


async def test_catalog_contract(monkeypatch, tmp_path):
    from magic_scraper import public_catalog

    monkeypatch.setattr(store, "ROOT", tmp_path / "runs")
    assert (await find_tools("DBLP"))["matches"][0]["name"] == "read_public_catalog"
    for invalid in (
        {"catalog": "internet_archive", "subject": 'a" OR *'},
        {"catalog": "crossref", "subject": "x"},
        {"catalog": "internet_archive", "subject": "Art", "url": "https://example.org/"},
    ):
        result = await run_tool("read_public_catalog", {"request": invalid})
        assert result["status"] == "invalid_arguments"

    async def fixture(request, *, row_path):
        assert (
            request.browser == "off"
            and not request.access_profile
            and request.respect_robots
            and not request.allow_private
        )
        assert urlsplit(request.url).hostname == "archive.org" and row_path == "/response/docs"
        rows = [dict(identifier="book", openlibrary_work="OL1W", title="Stars")]
        path = store.start_run()
        summary = dict(status="ok", stop="no_next_link", pages=1, requests=2, url=request.url)
        return store.brief(
            store.save_index(
                path,
                summary,
                store.write_sections(path, dict(records=rows, pagination=[dict(rows=1, total=1, offset=0)])),
            )
        )

    monkeypatch.setattr(public_catalog, "scrape_pages", fixture)
    result = await run_tool("read_public_catalog", {"request": bookquery().model_dump()})
    assert result["status"] == "ok"
    assert (await read_result(result["run_id"], "records"))["rows"][0]["archive_ids"] == ["book"]
    assert (await read_result(result["run_id"], "sources"))["rows"][0]["run_id"] == result["source_run_id"]
