"""Bounded queries of independent public metadata catalogs, with source evidence."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Literal
from urllib.parse import quote, urlencode

from pydantic import Field, model_validator

from .keychain_results import brief, checked_file, load_index, run_path, save_index, start_run, write_sections
from .models import DiscoveryRequest, Model
from .page_scrape import preview, scrape_pages


class CatalogRequest(Model):
    catalog: Literal["internet_archive", "crossref"]
    subject: str = Field(default="", max_length=140)
    issn: str = Field(default="", pattern=r"^(?:[0-9]{4}-[0-9]{3}[0-9X])?$")
    volume: str = Field(default="", max_length=32)
    year: int | None = Field(default=None, ge=1601, le=2099)
    page: int = Field(default=1, ge=1, le=1000)
    max_pages: int = Field(default=1, ge=1, le=10)

    @model_validator(mode="after")
    def check_selection(self):
        if self.catalog == "internet_archive":
            if (
                self.page + self.max_pages - 1 > 1000
                or self.issn
                or self.volume
                or self.year
                or not self.subject.strip()
                or re.search(r'["\\\x00-\x1f*?]', self.subject)
            ):
                raise ValueError("Supply only a literal, nonempty book subject and page options")
        elif (
            self.subject
            or not self.issn
            or not self.year
            or not self.volume.strip()
            or self.page + self.max_pages - 1 > 10
        ):
            raise ValueError("Supply a journal ISSN, publication year and volume within the first 10 pages")
        return self

    def source(self):
        if self.catalog == "internet_archive":
            params = {
                "q": f'mediatype:texts AND subject:"{self.subject.strip()}" AND openlibrary_work:*',
                "fl[]": ["identifier", "title", "openlibrary_work", "year", "creator", "subject"],
                "sort[]": "identifier asc",
                "rows": 1000,
                "page": self.page,
                "output": "json",
            }
            return "https://archive.org/advancedsearch.php?" + urlencode(params, doseq=True), "/response/docs"
        # Publication dates can fall outside the year printed on the volume.
        params = {
            "filter": f"from-pub-date:{self.year - 1}-01-01,until-pub-date:{self.year + 1}-12-31",
            "rows": 1000,
            "offset": (self.page - 1) * 1000,
            "select": "DOI,title,volume,issue,published,ISSN,URL,type,container-title",
        }
        return f"https://api.crossref.org/journals/{self.issn}/works?" + urlencode(params), "/message/items"


def strings(value):
    values = value if isinstance(value, list) else [value]
    return [s.strip() for s in values if isinstance(s, str) and s.strip()]


def catalog_rows(query, rows):
    unique = {}
    excluded = invalid = duplicates = conflicts = 0
    for row in rows:
        if not isinstance(row, dict):
            invalid += 1
            continue
        title = next(iter(strings(row.get("title"))), None)
        if query.catalog == "internet_archive":
            identifier = row.get("identifier")
            works = strings(row.get("openlibrary_work"))
            if (
                not title
                or not isinstance(identifier, str)
                or not re.fullmatch(r"[\w.-]{1,256}", identifier)
                or not works
                or identifier in (".", "..")
                or len(works) > 50
                or len(title) * len(works) > 100_000
            ):
                invalid += 1
                continue
            for work in works:
                if not re.fullmatch("OL[0-9]{1,20}W", work):
                    invalid += 1
                    continue
                if work in unique:
                    duplicates += 1
                    entry = unique[work]
                    if identifier not in entry["archive_ids"]:
                        entry["archive_ids"].append(identifier)
                    continue
                unique[work] = dict(
                    openlibrary_work=work,
                    title=title,
                    archive_ids=[identifier],
                    archive_url="https://archive.org/details/" + quote(identifier, safe=""),
                    work_url="https://openlibrary.org/works/" + work,
                )
        else:
            if query.issn not in strings(row.get("ISSN")) or not row.get("volume"):
                invalid += 1
                continue
            if str(row["volume"]) != query.volume.strip():
                excluded += 1
                continue
            doi = row.get("DOI")
            if not title or not isinstance(doi, str) or not re.fullmatch(r"10\.[0-9]+/\S+", doi):
                invalid += 1
                continue
            record = dict(
                DOI=doi,
                title=title,
                volume=query.volume.strip(),
                issue=row.get("issue"),
                published=row.get("published"),
                url="https://doi.org/" + quote(doi, safe="/"),
            )
            if doi.casefold() in unique:
                duplicates += 1
                conflicts += int(unique[doi.casefold()] != record)
            else:
                unique[doi.casefold()] = record
    return list(unique.values()), dict(
        excluded_other_volumes=excluded, invalid=invalid, repeated_ids=duplicates, conflicts=conflicts
    )


def source_checks(query, rows, pages):
    """Compare source IDs and offsets before treating a bounded result as consistent."""
    identity = "identifier" if query.catalog == "internet_archive" else "DOI"
    ids = [
        r[identity].casefold() if identity == "DOI" else r[identity]
        for r in rows
        if isinstance(r, dict) and isinstance(r.get(identity), str)
    ]
    warnings = []
    if len(ids) != len(set(ids)):
        warnings.append("overlapping_source_ids")
    if (
        not pages
        or any(
            p.get("offset") != (query.page + i - 1) * 1000
            or type(p.get("total")) is not int
            or p["total"] != pages[0].get("total")
            or p.get("rows") != min(1000, max(0, p["total"] - p["offset"]))
            for i, p in enumerate(pages)
        )
        or sum(p["rows"] for p in pages) != len(rows)
    ):
        warnings.append("catalog_page_counts_unverified")
    return warnings


def summarize(query, raw):
    root = run_path(raw["run_id"])
    sections = load_index(root)["sections"]
    receipt = sections["records"]
    if receipt["rows"] > 10000 or receipt["bytes"] > 16_000_000:
        raise ValueError("Reduce the number of catalog pages")
    with checked_file(root, receipt).open("rb") as stream:
        rows = [json.loads(line) for line in stream]
    if len(rows) != receipt["rows"]:
        raise ValueError("Catalog receipt row count changed")
    records, counts = catalog_rows(query, rows)
    pages = []
    if "pagination" in sections:
        with checked_file(root, sections["pagination"]).open("rb") as stream:
            pages = [json.loads(line) for line in stream]
    warnings = list(raw.get("warnings", [])) + source_checks(query, rows, pages)
    partial = raw["status"] != "ok" or counts["invalid"] or counts["conflicts"] or warnings
    source = dict(
        catalog=query.catalog,
        url=raw["url"],
        run_id=raw["run_id"],
        records_sha256=receipt["sha256"],
        rows=len(rows),
        stop=raw["stop"],
        warnings=raw.get("warnings", []),
    )
    summary = dict(
        catalog=query.catalog,
        status="partial" if partial else "ok" if records else "no_match",
        stop=raw["stop"],
        requests=raw["requests"],
        pages=raw["pages"],
        source_rows=len(rows),
        distinct_records=len(records),
        warnings=warnings,
        whole_site_complete=False,
        query=query.model_dump(exclude_defaults=True),
        source_run_id=raw["run_id"],
        url=raw["url"],
        **counts,
    )
    if raw.get("pagination"):
        summary["source_pagination"] = raw["pagination"]
    if raw.get("continuation") and raw["stop"] == "page_limit":
        following = query.page + raw["pages"]
        cap = 10 if query.catalog == "crossref" else 1000
        if following <= cap:
            summary["next_request"] = {
                **summary["query"],
                "page": following,
                "max_pages": min(query.max_pages, cap - following + 1),
            }
    path = start_run()
    result = brief(save_index(path, summary, write_sections(path, dict(records=records, sources=[source]))))
    result["preview"] = preview(records, 3)
    return result


async def read_catalog(query: CatalogRequest):
    url, path = query.source()
    request = DiscoveryRequest(
        url=url,
        max_pages=query.max_pages,
        browser="off",
        max_requests=16,
        max_response_bytes=3_000_000,
        max_total_bytes=15_000_000,
        delay=1.0,
    )
    raw = await scrape_pages(request, row_path=path)
    if not raw.get("sections", {}).get("records"):
        return {
            **raw,
            "catalog": query.catalog,
            "status": "no_match" if raw["status"] == "ok" else raw["status"],
            "distinct_records": 0,
        }
    return await asyncio.to_thread(summarize, query, raw)
