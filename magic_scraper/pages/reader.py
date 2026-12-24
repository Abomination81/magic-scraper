"""Read a single source, optionally rendering or expanding it into queued pages."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from urllib.parse import unquote, urldefrag, urlsplit

from .. import captcha
from ..browser_document import ChromiumDocuments
from ..browser_runtime import BrowserRuntime
from ..models import Observation
from ..page_data import next_numbered_url
from ..page_extract import Page, absolute, extract_html
from ..page_files import extract_observation
from ..page_recipes import recall_recipe
from ..page_tableau import tableau_pages
from ..tableau_spec import is_view
from ..transport import classify
from ..urls import safe_url
from .fetch import fetch
from .listing_move import (
    confirms_sku,
    homepage_candidate,
    matches_location,
    replacement,
    verified_product,
    verified_short_route,
)
from .progress import PageRun
from .render import display_error_response, render_page


def _replay_next_api_url(chosen: dict, transport) -> str:
    if chosen.get("method") != "GET":
        return ""
    raw_url = chosen.get("url", "")
    if not raw_url or "[REDACTED]" in unquote(raw_url) or not transport.in_scope(raw_url):
        return ""
    if chosen.get("next_url"):
        candidate = absolute(chosen["next_url"], raw_url)
        if "[REDACTED]" in unquote(candidate):
            return ""
        return candidate if candidate and transport.in_scope(candidate) else ""
    if chosen.get("has_next"):
        nxt = next_numbered_url(raw_url)
        return nxt if nxt and transport.in_scope(nxt) else ""
    return ""


def _successful(obs: Observation) -> bool:
    return obs.state == "accessible" and 200 <= (obs.status_code or 0) < 300


def _html_interstitial(obs: Observation) -> bool:
    """A header-only block cannot be reassessed from the DOM alone."""
    if obs.state != "challenge" or obs.error or obs.truncated or not obs.body.strip():
        return False
    mime = obs.headers.get("content-type", "").partition(";")[0].strip().lower()
    status = obs.status_code or 0
    # Cloudflare and similar checks arrive as 403 or 503 pages. Run one only if it can be solved.
    if not 200 <= status < 300 and not (status in (403, 503) and captcha.can_solve()):
        return False
    if status == 206:
        return False
    if mime not in ("text/html", "application/xhtml+xml"):
        return False
    return classify(obs.status_code, obs.body, mime) == "challenge"


class PageReader:
    def __init__(
        self,
        run: PageRun,
        browser_factory: Callable[[str], AbstractAsyncContextManager[BrowserRuntime]],
        resources: AsyncExitStack,
    ):
        self.run = run
        self.browser_factory = browser_factory
        self.resources = resources
        self.runtime: BrowserRuntime | None = None
        self.documents: ChromiumDocuments | None = None
        self.cached_recipe = (
            recall_recipe(run.plan.request.url)
            if run.plan.remember_api and not run.plan.force_render
            else None
        )

    async def _browser(self, mode: str) -> BrowserRuntime:
        if self.runtime is None:
            self.runtime = await self.resources.enter_async_context(self.browser_factory(mode))
        return self.runtime

    async def start(self) -> None:
        """Forced rendering must use the browser even for the initial document."""
        run = self.run
        if run.rendering is None:
            return
        try:
            runtime = await self._browser("chromium")
            self.documents = ChromiumDocuments(runtime, run.discovery.transport)
            self.resources.push_async_callback(self._close_documents)
            run.rendering.update(started=True, engine=runtime.selected)
        except Exception as exc:
            run.stop = "browser_start_failed"
            run.errors.append({"url": safe_url(run.target), "reason": run.stop, "error": type(exc).__name__})

    async def _close_documents(self) -> None:
        assert self.documents is not None and self.run.rendering is not None
        self.run.rendering.update(
            document_requests=self.documents.requests,
            documents_rendered=self.documents.committed,
            length_checks=dict(self.documents.length_checks),
        )
        if self.documents.http_requests:
            self.run.rendering["http2_recovery"] = {
                "transport": "httpx",
                "requests": self.documents.http_requests,
            }
        if self.documents.retried_errors:
            self.run.rendering["retried_errors"] = dict(self.documents.retried_errors)
        if self.documents.script_errors:
            self.run.rendering["script_errors"] = dict(self.documents.script_errors)
        if self.documents.app_readiness:
            self.run.rendering["app_readiness"] = dict(self.documents.app_readiness)
        await self.documents.close()

    async def _try_recipe(self, recipe: dict) -> Page | None:
        run = self.run
        plan = run.plan
        url = recipe.get("api_url")
        if not url or url == run.target or not run.discovery.transport.in_scope(url):
            return None
        obs = await fetch(run.discovery, url, binary=True, rules_recovery=run.rules_recovery)
        if obs.state == "challenge":
            # Report the endpoint that actually responded, before the origin-wide hold.
            run.observation = obs
            await self._report_error(obs)
            return None
        if _successful(obs):
            path = recipe.get("row_path") or None
            try:
                page = await asyncio.to_thread(extract_observation, obs, url, plan.selection, path)
            except (ValueError, RecursionError):
                pass
            else:
                if page.kind == "json" and page.sections.get("records"):
                    run.observation, run.engine = obs, obs.engine
                    run.target = urldefrag(obs.url).url
                    run.visited.update((plan.request.url, run.target))
                    run.active_row_path = path
                    run.winning_api_url, run.winning_row_path = url, path or ""
                    run.recipe_reused = True
                    return page
        run.recipe_healed = True
        return None

    async def _report_error(self, obs: Observation) -> None:
        run = self.run
        run.stop = obs.state if obs.state != "accessible" else "unexpected_http_status"
        error = {"url": safe_url(obs.url), "status_code": obs.status_code, "reason": run.stop}
        if obs.error and re.fullmatch(r"\w+Error", obs.error):
            error["error"] = obs.error
        run.errors.append(error)
        if run.rendering is not None and run.stop == "challenge":
            if obs.status_code:
                run.rendering["challenge_stage"] = "document_response"
            elif run.rules_recovery.get("state") == "challenge" and run.rules_recovery.get("status_code"):
                run.rendering["challenge_stage"] = "rules_response"
            else:
                run.rendering["challenge_stage"] = "access_hold"
        if (
            run.rendering is not None
            and obs.status_code
            and obs.body
            and not obs.truncated
            and "html" in obs.headers.get("content-type", "").lower()
        ):
            try:
                run.rendering["error_view"] = await display_error_response(self.runtime, obs)
            except Exception as exc:
                run.rendering["error_view"] = {"error": type(exc).__name__}

    def _is_dashboard(self, page: Page, obs: Observation) -> bool:
        run = self.run
        plan = run.plan
        return (
            not run.pages
            and not run.recipe_reused
            and (
                plan.tableau is not None
                or (
                    is_view(plan.request.url)
                    and run.target == plan.request.url
                    and page.kind == "html"
                    and not plan.row
                    and not plan.fields
                    and ("tsconfigcontainer" in obs.body.lower() or "tableau.embedding" in obs.body.lower())
                )
            )
        )

    async def _dashboard(self) -> Page | None:
        run = self.run
        request = run.plan.request
        if request.browser == "off":
            run.stop = "tableau_renderer_required"
            return None
        dashboard, failure = await tableau_pages(run.discovery, run.plan.tableau, request.max_pages)
        if not dashboard:
            run.stop = failure or "tableau_unavailable"
            return None
        run.engine = "tableau_embedding_api"
        run.pending.extend(dashboard[1:])
        return dashboard[0]

    def _needs_render(self, page: Page, fragment: str) -> bool:
        run = self.run
        plan = run.plan
        if run.failed_render or run.recipe_reused or plan.request.browser == "off" or page.kind != "html":
            return False
        return bool(
            plan.force_render
            or plan.request.browser != "auto"
            or page.needs_browser
            or plan.allowed_posts
            or plan.validated_actions
            or (plan.request.max_pages > 1 and page.sections.get("pagination"))
            or plan.wait_for
            or plan.scrolls
            or fragment.startswith(("/", "!"))
        )

    def _select_endpoint(self, page: Page) -> None:
        run = self.run
        chosen = next((s for s in page.sections.get("network", []) if s.get("selected")), None)
        if not chosen or chosen.get("method") != "GET":
            return
        run.winning_api_url = chosen.get("url", "")
        run.winning_row_path = chosen.get("row_path", "")
        if not run.pending and not page.next_url:
            replay_url = _replay_next_api_url(chosen, run.discovery.transport)
            if replay_url:
                page.next_url = replay_url
                run.active_row_path = chosen.get("row_path") or None
            elif chosen.get("has_next") or chosen.get("next_url"):
                page.warnings.append("unresolved_pagination")

    async def _render(self, page: Page, obs: Observation) -> Page | None:
        run = self.run
        plan = run.plan
        request = plan.request
        try:
            runtime = await self._browser(request.browser)
            async with captcha.time_limit(72 if request.max_pages > 10 else 48) as deadline:
                if self.documents is not None:
                    self.documents.render_deadline = deadline.when()
                    self.documents.empty_app_root = (
                        page.empty_app_root
                        if _successful(obs) and not plan.wait_for and not plan.validated_actions
                        else ""
                    )
                rendered, failure, extra = await render_page(
                    runtime,
                    run.discovery,
                    obs,
                    run.target,
                    plan.selection,
                    plan.wait_for,
                    plan.scrolls,
                    plan.allowed_posts,
                    request.max_pages - len(run.pages),
                    actions=plan.validated_actions,
                    documents=self.documents,
                    replay=run.replay,
                )
            if failure:
                if failure == "challenge" and run.rendering is not None:
                    run.rendering["challenge_stage"] = "rendered_dom"
                run.stop = failure
                error = {"url": safe_url(run.target), "reason": run.stop, "status_code": obs.status_code}
                if note := next((w for w in rendered.warnings if w.startswith("captcha_")), ""):
                    error["captcha"] = note
                run.errors.append(error)
                return None
            run.pending.extend(extra)
            page, run.engine = rendered, runtime.selected
            if page.method == "browser_json":
                self._select_endpoint(page)
        except Exception as exc:
            if plan.force_render:
                if obs.state == "challenge":
                    await self._report_error(obs.model_copy(update={"error": type(exc).__name__}))
                    return None
                run.stop = "render_failed"
                run.errors.append(
                    {"url": safe_url(run.target), "reason": run.stop, "error": type(exc).__name__}
                )
                return None
            page.warnings.append("render_failed:" + type(exc).__name__)
            run.failed_render = True
        return page

    async def read(self) -> Page | None:
        run = self.run
        plan = run.plan
        if run.pending:
            return run.pending.popleft()
        if run.target in run.visited:
            run.stop = "pagination_loop"
            return None
        if not run.pages and self.cached_recipe:
            cached = await self._try_recipe(self.cached_recipe)
            if cached is not None or run.stop:
                return cached
        run.visited.add(run.target)
        run.document_trace.clear()
        obs = await fetch(
            run.discovery,
            run.target,
            htmx=run.htmx,
            binary=True,
            documents=self.documents,
            rules_recovery=run.rules_recovery,
            trace=run.document_trace,
        )
        run.observation = obs
        if (
            (obs.state == "not_found" or plan.replacement_sku)
            and not run.pages
            and {"sku", "price"} <= plan.want_schema.keys()
            and plan.request.max_pages == 1
            and not (plan.request.access_profile or plan.validated_actions or plan.allowed_posts)
            and not (
                plan.row or plan.fields or plan.field_paths or plan.row_path or plan.htmx or plan.tableau
            )
        ):
            if candidate := homepage_candidate(run.target, obs, plan.replacement_url, plan.replacement_sku):
                requested = run.target
                initial = await self._read_response(obs)
                if (
                    initial is None
                    or run.failed_render
                    or run.pending
                    or initial.kind != "html"
                    or initial.sections.get("product_details")
                ):
                    return initial
                run.target = requested
                return await self._read_replacement(obs, candidate, short_route=True)
            candidate = await asyncio.to_thread(replacement, run.target, obs, plan.replacement_url)
            if candidate:
                return await self._read_replacement(obs, candidate)
        return await self._read_response(obs)

    async def _read_replacement(
        self, original: Observation, candidate: str, *, short_route: bool = False
    ) -> Page | None:
        run = self.run
        requested = run.target
        audit = run.listing_recovery = {
            "original": safe_url(original.url),
            "original_status": original.status_code,
            "candidate": safe_url(candidate),
            "source": "supplied" if run.plan.replacement_url else "canonical",
            "verified": False,
        }
        if short_route:
            audit.update(
                original=safe_url(requested),
                original_status=next(
                    (hop["status_code"] for hop in run.document_trace if hop.get("status_code")), None
                ),
                redirected_to=safe_url(original.url),
                redirected_status=original.status_code,
                check="same_slug_and_supplied_sku",
            )
        # Reuse the same browser context, rules and budgets for one candidate.
        obs = await fetch(
            run.discovery,
            candidate,
            binary=True,
            documents=self.documents,
            rules_recovery=run.rules_recovery,
            trace=run.document_trace,
        )
        audit.update(status=obs.status_code, state=obs.state, destination=safe_url(obs.url))
        if not _successful(obs):
            run.observation = obs
            await self._report_error(obs)
            return None
        location_ok = obs.url == candidate if short_route else matches_location(requested, obs.url)
        if location_ok and "html" in obs.headers.get("content-type", "").lower():
            run.observation = obs
            run.target = candidate
            page = await self._read_response(obs)
            if page is None:
                return None
            if short_route:
                verified = await asyncio.to_thread(verified_short_route, page, obs, run.plan.replacement_sku)
            else:
                verified = verified_product(page, requested) and (
                    not run.plan.replacement_sku or confirms_sku(page, run.plan.replacement_sku)
                )
            if verified:
                audit.update(verified=True, state="matched_product")
                page.warnings.append("verified_listing_move")
                return page
        # Discard a different model or a redirect to a catalog, including any queued rows.
        run.pending.clear()
        run.observation, run.target = original, requested
        audit["state"] = "identity_unverified"
        if short_route:
            run.stop = "listing_identity_unverified"
            run.errors.append({"url": safe_url(requested), "reason": run.stop})
        else:
            await self._report_error(original)
        return None

    def _can_probe_render(self, obs: Observation) -> bool:
        """Only skip raw extraction when the rendered DOM must replace the HTML."""
        run = self.run
        plan = run.plan
        return (
            plan.force_render
            and self.documents is not None
            and plan.request.browser != "off"
            and not run.failed_render
            and not run.recipe_reused
            and _successful(obs)
            and obs.status_code != 206
            and not obs.error
            and not obs.truncated
            and bool(obs.body)
            and obs.headers.get("content-type", "").partition(";")[0].strip().lower() == "text/html"
            and plan.tableau is None
            and not is_view(plan.request.url)
            and not plan.fast_css
            and not any(plan.selection)
            and run.active_row_path is None
        )

    async def _read_response(self, obs: Observation) -> Page | None:
        run = self.run
        plan = run.plan
        if not _successful(obs) and not (plan.force_render and _html_interstitial(obs)):
            await self._report_error(obs)
            return None
        fragment = urlsplit(run.target).fragment
        run.target = urldefrag(obs.url).url + ("#" + fragment if fragment else "")
        run.visited.add(run.target)
        run.engine = obs.engine
        if self._can_probe_render(obs):
            page = await asyncio.to_thread(
                extract_html, obs.body.lstrip("\ufeff"), run.target, plan.selection, render_probe=True
            )
        else:
            page = await asyncio.to_thread(
                extract_observation,
                obs,
                run.target,
                plan.selection,
                run.active_row_path,
                fast_css=plan.fast_css,
            )
        dashboard = self._is_dashboard(page, obs)
        if obs.state == "challenge" and (page.kind != "html" or dashboard):
            await self._report_error(obs)
            return None
        if dashboard:
            page = await self._dashboard()
            if page is None:
                return None
        if self._needs_render(page, fragment):
            return await self._render(page, obs)
        return page
