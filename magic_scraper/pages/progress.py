"""Accumulate a single run, enforce its bounds and decide where pagination stops."""

from __future__ import annotations

import asyncio
import hashlib
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..discovery import Discovery
from ..keychain_results import encode
from ..models import Observation
from ..page_extract import Page
from ..urls import safe_url
from .options import PagePlan
from .records import bounded_sections, index_network_sections, page_report

if TYPE_CHECKING:
    from ..page_replay import ReplayCapture

RESULTS_UNAVAILABLE_WARNINGS = frozenset(
    {"search_service_unavailable", "unpopulated_results_container", "scripted_page_without_records"}
)


@dataclass(slots=True)
class PageRun:
    plan: PagePlan
    discovery: Discovery
    target: str = field(init=False)
    active_row_path: str | None = field(init=False)
    htmx: bool = field(init=False)
    output_bytes: int = field(init=False)
    rendering: dict | None = field(init=False)
    failed_render: bool = False
    rules_recovery: dict = field(default_factory=dict)
    document_trace: list[dict] = field(default_factory=list)
    listing_recovery: dict = field(default_factory=dict)
    stop: str = ""
    pages: list[dict] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
    sections: defaultdict[str, list] = field(default_factory=lambda: defaultdict(list))
    visited: set[str] = field(default_factory=set)
    hashes: set[str] = field(default_factory=set)
    pending: deque[Page] = field(default_factory=deque)
    observation: Observation | None = None
    engine: str = ""
    winning_api_url: str = ""
    winning_row_path: str = ""
    recipe_reused: bool = False
    recipe_healed: bool = False
    replay: ReplayCapture | None = None

    def __post_init__(self):
        self.target = self.plan.request.url
        self.htmx = self.plan.htmx
        self.active_row_path = self.plan.row_path
        self.output_bytes = 4 * self.plan.request.max_total_bytes
        self.rendering = {"mode": "always", "started": False} if self.plan.force_render else None

    async def accept(self, page: Page) -> None:
        """Record a page after validation. Queued pages share their parent's observation."""
        assert self.observation is not None
        if "pdf_password_required" in page.warnings:
            self.stop = "authentication_required"
            return
        if page.kind == "file":
            self.stop = "file_requires_download"
            return
        if self.plan.row_path is not None and page.kind != "json":
            self.stop = "expected_json"
            return
        if (self.plan.row or self.plan.fields) and page.kind != "html":
            self.stop = "expected_html"
            return
        if page.kind == "tableau":
            for entry in page.sections.get("links", []):
                entry["row"] += len(self.sections["records"])
        if page.sections.get("network"):
            index_network_sections(page, len(self.sections["network"]), len(self.sections["network_records"]))
        self.output_bytes = await asyncio.to_thread(bounded_sections, page, self.output_bytes)
        identity = self.observation.content_hash
        if self.engine != "httpx":
            identity = hashlib.sha256(encode(page.sections).encode()).hexdigest()
        if "page_number_mismatch" in page.warnings:
            self.stop = "page_number_mismatch"
            self.errors.append({"url": safe_url(self.target), "reason": self.stop})
            return
        if identity in self.hashes:
            self.stop = "duplicate_page"
            return
        self.hashes.add(identity)
        self.pages.append(
            page_report(page.observed_url or self.target, self.observation, page, self.engine, self.sections)
        )
        for key, values in page.sections.items():
            self.sections[key].extend(values)
        self._advance(page)

    def _advance(self, page: Page) -> None:
        if self.output_bytes <= 0:
            self.stop = "extraction_output_limit"
            return
        if "search_requires_input" in page.warnings:
            self.stop = "search_requires_input"
            return
        if (self.plan.row or self.plan.fields) and not page.sections.get("records"):
            self.stop = "no_selector_matches"
            return
        if not page.sections.get("records") and RESULTS_UNAVAILABLE_WARNINGS.intersection(page.warnings):
            self.stop = "results_unavailable"
            return
        if (
            not any(
                page.sections.get(k)
                for k in (
                    "records",
                    "text",
                    "document",
                    "downloads",
                    "datasets",
                    "images",
                    "network_records",
                )
            )
            and not page.method
        ):
            self.stop = "empty_page"
            return
        if self.pending:
            return
        self._paginate(page)

    def _paginate(self, page: Page) -> None:
        grid = (page.sections.get("pagination") or [{}])[0]
        if grid.get("source") == "search" and grid.get("has_next"):
            self.stop = (
                "page_limit" if len(self.pages) == self.plan.request.max_pages else "interactive_pagination"
            )
            self.target = page.next_url
            return
        if grid.get("source") == "tableau":
            if grid["reader_pages"] > 1:
                self.stop = "tableau_reader_limit"
            elif grid.get("page", 1) < grid.get("pages", 1):
                self.stop = (
                    "page_limit" if len(self.pages) == self.plan.request.max_pages else "tableau_incomplete"
                )
            else:
                self.stop = "selection_read"
            self.target = ""
            return
        if (
            grid.get("source") == "datatables"
            and grid.get("offset", 0) + len(page.sections.get("records", [])) < grid["total"]
        ):
            self.stop = (
                "page_limit" if len(self.pages) >= self.plan.request.max_pages else "interactive_pagination"
            )
            self.target = ""
            return
        self.htmx = page.next_htmx
        self.target = page.next_url
        if not self.target:
            self.stop = (
                "unresolved_pagination" if "unresolved_pagination" in page.warnings else "no_next_link"
            )
