"""Bounded URL reads and optional read-only rendering for the compact MCP server."""

from __future__ import annotations

import csv
from contextlib import AsyncExitStack

from lxml import etree

from . import captcha
from .browser_runtime import BrowserRuntime
from .discovery import Discovery
from .models import DiscoveryRequest
from .pages.fetch import fetch, read_post
from .pages.grid import grid_pages
from .pages.options import PagePlan
from .pages.progress import PageRun
from .pages.reader import PageReader
from .pages.records import bounded_sections, index_network_sections, page_report, preview
from .pages.render import render_page
from .pages.results import NEXT_TOOL, finish
from .urls import safe_url

__all__ = [
    "NEXT_TOOL",
    "bounded_sections",
    "fetch",
    "grid_pages",
    "index_network_sections",
    "page_report",
    "preview",
    "read_post",
    "render_page",
    "scrape_pages",
]


async def _collect(run: PageRun, reader: PageReader) -> None:
    try:
        async with captcha.time_limit(90) as deadline:
            run.discovery.transport.collection_deadline = deadline
            await reader.start()
            while not run.stop and len(run.pages) < run.plan.request.max_pages:
                page = await reader.read()
                if page is None:
                    break
                await run.accept(page)
            if not run.stop:
                run.stop = "page_limit"
    except TimeoutError:
        run.stop = "time_limit"
    except (ValueError, RecursionError, csv.Error, etree.XMLSyntaxError) as exc:
        run.stop = "invalid_source_or_selection"
        run.errors.append({"url": safe_url(run.target), "reason": type(exc).__name__})


async def scrape_pages(
    request: DiscoveryRequest,
    *,
    row="",
    fields=None,
    row_path=None,
    next_selector="",
    htmx=False,
    tableau=None,
    wait_for="",
    scrolls=0,
    force_render=False,
    allowed_read_posts=None,
    want=None,
    normalize=False,
    actions=None,
    since_run="",
    key_field="",
    expected_total=None,
    required_fields=None,
    fast_css=False,
    strict=False,
    field_paths=None,
    nullable_fields=None,
    use_memory=True,
    revalidate=False,
    replacement_url="",
    replacement_sku="",
    expected_gtin="",
    transport=None,
    browser_factory=None,
    capture_replay=False,
):
    plan = PagePlan(
        request=request,
        replacement_url=replacement_url,
        replacement_sku=replacement_sku,
        expected_gtin=expected_gtin,
        row=row,
        fields=fields,
        row_path=row_path,
        next_selector=next_selector,
        htmx=htmx,
        tableau=tableau,
        wait_for=wait_for,
        scrolls=scrolls,
        force_render=force_render,
        allowed_read_posts=allowed_read_posts,
        want=want,
        normalize=normalize,
        actions=actions,
        since_run=since_run,
        key_field=key_field,
        expected_total=expected_total,
        required_fields=required_fields,
        fast_css=fast_css,
        strict=strict,
        field_paths=field_paths,
        nullable_fields=nullable_fields,
        use_memory=use_memory,
        revalidate=revalidate,
    )
    if capture_replay:
        from .page_replay import ReplayCapture

        capture = ReplayCapture.from_plan(plan)
    discovery = Discovery(request, transport=transport)
    async with AsyncExitStack() as resources:
        resources.push_async_callback(discovery.transport.close)
        if plan.revalidate:
            discovery.transport.enable_revalidation()
        run = PageRun(plan, discovery, replay=capture if capture_replay else None)
        await _collect(run, PageReader(run, browser_factory or BrowserRuntime, resources))
    return await finish(run)
