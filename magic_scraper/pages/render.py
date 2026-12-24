"""Render a page in its original browser context."""

from __future__ import annotations

import asyncio
from collections import Counter
from urllib.parse import urlsplit

from .. import captcha
from ..page_data import api_pagination_hints
from ..page_extract import Page, extract_html, json_rows, load_json
from ..page_search import pager, search_pages
from ..page_sources import add_product_metadata, contextual_array, network_datasets, product_metadata
from ..transport import classify
from ..urls import fetch_url, normalize_url, origin, safe_url
from ..worker_policy import new_page
from .fetch import fetch, read_post
from .grid import grid_pages
from .progress import RESULTS_UNAVAILABLE_WARNINGS


async def _bounded_html(reader, max_bytes):
    html = await reader.content()
    if len(html.encode()) > max_bytes:
        raise ValueError("rendered_dom_limit")
    return html


async def display_error_response(runtime, source):
    """Display the received HTML once, outside the site's session and the extraction path."""
    context = await runtime.browser.new_context(
        offline=True, java_script_enabled=False, service_workers="block", accept_downloads=False
    )
    address = "https://response.invalid/"
    served = False

    async def intercept(route):
        nonlocal served
        req = route.request
        if served or req.resource_type != "document" or req.url != address:
            return await route.abort()
        served = True
        await route.fulfill(
            status=source.status_code,
            content_type="text/html; charset=utf-8",
            headers={
                "Content-Security-Policy": (
                    "sandbox; default-src 'none'; style-src 'unsafe-inline'; "
                    "img-src data:; form-action 'none'; base-uri 'none'"
                )
            },
            body=source.body.encode(),
        )

    try:
        await context.route("**/*", intercept)
        page = await context.new_page()
        response = await page.goto(address, wait_until="domcontentloaded", timeout=5000)
        if not served or response is None or response.status != source.status_code:
            raise RuntimeError("Error document was not displayed")
        text = await page.locator("body").inner_text(timeout=1500)
        return {"mode": "offline", "status_code": response.status, "has_visible_text": bool(text.strip())}
    finally:
        await context.close()


async def render_page(
    runtime,
    discovery,
    source,
    target,
    selection,
    wait_for,
    scrolls,
    allowed_posts,
    page_limit,
    actions=None,
    documents=None,
    replay=None,
):
    """Use the shared transport and admit only declared JSON reads in addition to GET."""
    from playwright.async_api import TimeoutError as NavigationTimeout

    transport = discovery.transport
    context = (
        documents.context
        if documents
        else await transport.browser_context(runtime.browser, service_workers="block", accept_downloads=False)
    )
    blocked, responses, records = Counter(), [], []
    product_matches = []
    lock = asyncio.Lock()
    pending_reads = set()
    closing = False
    recovered = bool(getattr(documents, "http_origin", ""))
    served_main = reloaded = False
    navigation_wait = None
    failures = Counter()

    def record_block(reason, req):
        blocked[reason] += 1
        try:
            host = urlsplit(req.url).netloc.rsplit("@", 1)[-1][:255]
        except ValueError:
            host = ""
        failures[(host, req.resource_type, reason)] += 1

    async def intercept(route):
        nonlocal served_main, reloaded
        if closing:
            return await route.abort()
        req = route.request
        permitted_post = req.method == "POST" and req.url in allowed_posts
        if (req.method != "GET" and not permitted_post) or req.resource_type in ("media", "image", "font"):
            if req.method != "GET":
                record_block("non_get", req)
            return await route.abort()
        if req.resource_type == "document":
            if served_main or fetch_url(req.url) != fetch_url(source.url):
                record_block("additional_navigation", req)
                if req.frame == page.main_frame:
                    if fetch_url(req.url) == fetch_url(source.url):
                        reloaded = True
                        return await route.fulfill(status=204)
                    # Cancel without replacing the admitted DOM with Chromium's error page.
                    await route.abort("aborted")
                    # An inline redirect can stop parsing before DOMContentLoaded ever fires.
                    if navigation_wait is not None and navigation_wait.when() is None:
                        navigation_wait.reschedule(asyncio.get_running_loop().time() + 1)
                    return
                return await route.abort()
            served_main = True
            obs, payload = source, source.body.encode()
            content_type = "text/html; charset=utf-8"
        else:
            task = asyncio.current_task()
            pending_reads.add(task)
            try:
                async with lock:
                    if permitted_post:
                        obs = await read_post(discovery, req, allowed_posts)
                    else:
                        obs = await fetch(discovery, normalize_url(req.url), binary=True)
            except asyncio.CancelledError:
                if not closing:
                    raise
                return await route.abort()
            except (ValueError, OSError):
                record_block("unsupported_request", req)
                return await route.abort()
            finally:
                pending_reads.discard(task)
            if obs.state != "accessible":
                record_block(obs.state, req)
                return await route.abort()
            payload, content_type = obs.body_bytes, obs.headers.get("content-type", "")
            if req.resource_type in ("fetch", "xhr") and len(responses) < 100:
                try:
                    data = load_json(payload.decode("utf-8-sig"))
                    if not any(selection[:2]) and origin(obs.url) == origin(target):
                        if item := product_metadata(data, target):
                            product_matches.append(item)
                    path, rows = json_rows(data)
                    if path is None:
                        path, rows = contextual_array(data, target)
                    if rows:
                        responses.append(
                            {
                                "url": safe_url(obs.url),
                                "method": req.method,
                                "row_path": path,
                                **pager(data),
                                **api_pagination_hints(data),
                                "rows": len(rows),
                                "offset": len(records),
                                "sha256": obs.content_hash,
                            }
                        )
                        records.extend(rows)
                except (ValueError, RecursionError):
                    pass
        headers = {
            k: v
            for k, v in obs.response_header_pairs
            if k
            in (
                "content-security-policy",
                "access-control-allow-origin",
                "access-control-allow-credentials",
                "cross-origin-resource-policy",
                "x-content-type-options",
                "referrer-policy",
            )
        }
        if recovered and req.resource_type == "document":
            headers.update(documents.recovery_headers)
        await route.fulfill(status=obs.status_code, content_type=content_type, headers=headers, body=payload)

    try:
        if documents:
            page = await documents.prepare_render() if recovered else documents.page
            served_main = not recovered
        else:
            await context.route("**/*", intercept)
            page = await new_page(context)
        page.set_default_timeout(1000 * discovery.request.timeout)
        # Hundreds of serialized modules can outlive an individual HTTP request's timeout.
        interrupted = False
        try:
            async with asyncio.timeout(None) as navigation_wait:
                if documents:
                    await documents.commit(source, intercept)
                else:
                    await page.goto(target, wait_until="domcontentloaded", timeout=30_000)
        except NavigationTimeout:
            if not served_main or page.url == "about:blank":
                raise
            blocked["dom_timeout"] += 1
        except TimeoutError:
            if not navigation_wait.expired() or not served_main or page.url == "about:blank":
                raise
            interrupted = True
        finally:
            navigation_wait = None
        if wait_for:
            await page.locator(wait_for).first.wait_for(state="attached")
        for action in actions or []:
            locator = page.locator(action["selector"]).first
            kind = action["kind"]
            if kind == "click":
                await locator.click(timeout=5000)
            elif kind == "fill":
                await locator.fill(action["value"], timeout=5000)
            elif kind == "select":
                await locator.select_option(action["value"], timeout=5000)
            elif kind == "wait_for":
                await locator.wait_for(state="attached", timeout=5000)
            await page.wait_for_timeout(200)
        for _ in range(scrolls):
            await page.mouse.wheel(0, 1200)
            await page.wait_for_timeout(350)
        if not interrupted:
            try:
                # Lazy chunks can still be queued behind the per-host throttle after DOMContentLoaded.
                timeout = 12_000 if transport.requests > 50 else 3_000
                await page.wait_for_load_state("networkidle", timeout=timeout)
            except NavigationTimeout:
                blocked["network_idle_timeout"] += 1
        reader = documents if documents is not None else page
        html = await _bounded_html(reader, discovery.request.max_response_bytes)
        state = classify(200, html, "text/html")
        # Imperva and similar checks are blank pages that set a cookie and reload themselves.
        blank_check = state == "accessible" and reloaded and not await captcha.has_text(page)
        if blank_check:
            state = "challenge"
        captcha_notes = []
        if state == "challenge":
            # 2Captcha first, then a person in a visible browser window.
            note = await captcha.solve_page(page, html, url=page.url, challenge=blank_check)
            if note:
                captcha_notes.append(note)
            if captcha.solved(note):
                # Later pages may be read over HTTP rather than in this browser.
                for cookie in await page.context.cookies(page.url):
                    transport.client.cookies.set(
                        cookie["name"], cookie["value"], domain=cookie["domain"], path=cookie["path"]
                    )
            html = await _bounded_html(reader, discovery.request.max_response_bytes)
            if not blank_check or captcha.solved(note):
                state = classify(200, html, "text/html")
        if state != "accessible":
            return Page("html", warnings=[state, *captcha_notes]), state, []
        parsed = await asyncio.to_thread(extract_html, html, target, selection)
        if replay is not None:
            replay.rendered_html = html
            replay.product_matches = list(product_matches)
        add_product_metadata(parsed, product_matches)
        extra = await grid_pages(page, parsed, target, selection, discovery.request, page_limit)
        if (
            parsed.needs_browser
            and not parsed.sections.get("records")
            and not responses
            and RESULTS_UNAVAILABLE_WARNINGS.isdisjoint(parsed.warnings)
        ):
            parsed.warnings.append("scripted_page_without_records")
        if responses:
            network_datasets(parsed, target, list(responses), list(records), explicit=any(selection[:2]))
            if not extra and not any(selection[:2]):
                extra = await search_pages(
                    page, parsed, target, selection, discovery.request, page_limit, responses, records
                )
        if failures:
            parsed.sections["diagnostics"] = [
                {"host": host, "type": kind, "reason": reason, "count": n}
                for (host, kind, reason), n in failures.most_common(50)
            ]
        parsed.warnings.extend(captcha_notes)
        parsed.warnings.extend(f"browser_{key}:{n}" for key, n in sorted(blocked.items()))
        return parsed, "", extra
    finally:
        # Network idle is bounded. Stop both active and throttled reads before
        # another document starts or the HTTP client is released.
        closing = True
        reads = list(pending_reads)
        for task in reads:
            task.cancel()
        if reads:
            await asyncio.gather(*reads, return_exceptions=True)
        if documents:
            await documents.close_page()
        else:
            await context.unroute_all(behavior="ignoreErrors")
            await context.close()
            await context._magic_workers.close()
