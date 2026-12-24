"""Scoped browser transport for Tableau's supported data-reader API."""

import asyncio
import re
import uuid
from urllib.parse import urlsplit, urlunsplit

from .browser_runtime import BrowserRuntime
from .credentials import AUTH_HEADERS
from .tableau_access import configure_tableau_access
from .tableau_bridge import INVOKE, SETUP
from .urls import origin, safe_url

READ_COMMANDS = {
    "get-field-and-datasource",
    "get-selection",
    "api-get-data-schema-pres-model",
    "api-get-datasource-logical-table-ids",
    "api-get-worksheet-summary-logical-table-data",
    "get-categorical-domain",
    "get-parameter-models",
    "api-get-worksheet-logical-table-ids",
    "get-summary-data-columns-info",
    "create-summary-data-table-reader",
    "create-underlying-data-table-reader",
    "create-logical-data-table-reader",
    "get-data-table-reader-page",
    "release-data-table-reader",
    "get-filter-info",
    "get-worksheet-filters",
    "get-filter-domain",
    "get-categorical-filter-domain",
    "get-parameters",
    "get-datasources",
    "get-logical-tables",
    "api-get-data-source-logical-table-ids",
    "api-get-data-sources",
    "api-get-filters",
    "api-get-parameters",
    "api-get-summary-data-columns",
    "api-get-categorical-filter-domain",
    "api-get-range-filter-domain",
    "api-get-categorical-filter",
    "api-get-range-filter",
    "api-get-relative-date-filter",
}
SESSION_COMMANDS = {
    "select-by-value",
    "activate-sheet",
    "goto-sheet",
    "set-parameter-value",
    "api-set-parameter-value",
    "categorical-filter-by-value",
    "categorical-filter",
    "api-apply-categorical-filter",
    "dashboard-categorical-filter",
    "set-auto-update-server",
}


def access_url(url):
    p = urlsplit(safe_url(url))
    path = re.sub(r"/sessions/[^/]+", "/sessions/[session]", p.path)
    path = re.sub(r"/tilecache/[^/]+", "/tilecache/[session]", path)
    return urlunsplit((p.scheme, p.netloc, path, p.query, ""))


def allowed_post(url):
    path = urlsplit(url).path
    return bool(
        re.fullmatch(r"/vizql/.+/bootstrapSession/sessions/[^/]+", path)
        or re.fullmatch(r"/vizql/.+/startSession/(?:sessions/[^/]+/)?viewing", path)
        or (
            "/vizql/" in path
            and "/commands/" in path
            and path.rsplit("/", 1)[-1] in READ_COMMANDS | SESSION_COMMANDS
        )
    )


class TableauApiError(ValueError):
    def __init__(self, code, *, permission=False, limit=False):
        self.code = code
        self.permission = permission or bool(re.search(r"permission|forbidden|authentication", code, re.I))
        self.limit = limit
        super().__init__("tableau:" + code)


class TableauBrowser:
    def __init__(self, discovery, *, timeout=15, mode="auto", binding=""):
        self.discovery = discovery
        self.transport = discovery.transport
        self.policy = discovery.request
        self.binding = binding
        self.timeout, self.mode = timeout, mode
        self.context = self.page = self.runtime = None
        self.tasks = set()
        self.route_tasks = set()
        self.events = []
        self.stopped = asyncio.Event()
        self.stop_reason = ""
        self.access_failure = ""
        self.cleanup = []
        self.reader_calls = 0
        self.bridge = origin(self.policy.url) + "/__magic_tableau_bridge_" + uuid.uuid4().hex

    @property
    def stop_reason(self):
        return self._stop_reason

    @stop_reason.setter
    def stop_reason(self, value):
        self._stop_reason = value
        if value:
            self.stopped.set()

    async def wait_ready(self):
        ready = asyncio.create_task(
            self.page.wait_for_function(
                "window.__magicTableau.ready || window.__magicTableau.error",
                timeout=getattr(self.policy, "tableau_load_timeout", 90) * 1000,
            )
        )
        stopped = asyncio.create_task(self.stopped.wait())
        try:
            await asyncio.wait((ready, stopped), return_when=asyncio.FIRST_COMPLETED)
            if self.stop_reason:
                raise TableauApiError(self.stop_reason, limit=True)
            await ready
        finally:
            for task in (ready, stopped):
                if not task.done():
                    task.cancel()
            await asyncio.gather(ready, stopped, return_exceptions=True)

    def permits_post(self, url):
        return allowed_post(url)

    def setup_args(self):
        return {"url": self.policy.url, "origin": origin(self.policy.url)}

    async def managed_route(self, route):
        task = asyncio.current_task()
        self.route_tasks.add(task)
        try:
            await self.route(route)
        finally:
            self.route_tasks.discard(task)

    async def route(self, route):
        req = route.request
        if req.url == self.bridge:
            return await route.fulfill(
                content_type="text/html", body="<!doctype html><meta charset=utf-8><body></body>"
            )
        if req.url.startswith(("data:", "blob:")):
            return await route.continue_()
        t, reason = self.transport, ""
        native = t.native
        phase = native.phase(req.url, req.method) if native else ""
        operation = native.binding if phase else ""
        if not t.in_scope(req.url) or not await t.public_address(req.url):
            reason = "request_scope_or_address"
        elif req.method not in ("GET", "HEAD", "OPTIONS") and not (
            req.method == "POST" and self.permits_post(req.url)
        ):
            reason = "unsupported_tableau_command"
        elif native and native.sensitive(req.url) and not phase:
            reason = "tableau_view_or_session_contract"
        elif t.access.gate(access_url(req.url), operation):
            gate = t.access.gate(access_url(req.url), operation)
            reason = "access:" + gate
            if phase:
                self.access_failure = gate
        elif not await self.discovery.robots_allowed(req.url):
            reason = "robots_disallow_or_unavailable"
        if not reason and (t.requests >= self.policy.max_requests or t.bytes >= self.policy.max_total_bytes):
            reason = self.stop_reason = "browser_request_or_byte_budget"
        if reason:
            if len(self.events) < 300:
                self.events.append(
                    {
                        "url": access_url(req.url),
                        "method": req.method,
                        "command": urlsplit(req.url).path.rsplit("/", 1)[-1]
                        if "/commands/" in req.url
                        else "resource",
                        "blocked": reason,
                    }
                )
            return await route.abort()
        t.requests += 1
        if self.policy.delay:
            await asyncio.sleep(self.policy.delay)
        if native:
            headers = {k: v for k, v in (await req.all_headers()).items() if k.lower() not in AUTH_HEADERS}
            if phase:
                headers.update(native.headers(t.profile, req.url, method=req.method))
                native.attempts[phase] += 1
                # continue_(headers=...) can carry injected headers across redirects.
                # Fetch one hop explicitly; a redirected credentialed read is not accepted.
                try:
                    response = await route.fetch(
                        headers=headers, max_redirects=0, timeout=self.timeout * 1000
                    )
                    if 300 <= response.status < 400:
                        self.stop_reason = "tableau_credential_redirect"
                        t.bytes += len(await response.body())
                        return await route.fulfill(status=502, body="Tableau credential redirect rejected")
                    native.accepted(req.url, phase, response.status)
                    self.observe_response(req.url, response.status, response.headers, operation)
                    await route.fulfill(response=response)
                except Exception:
                    self.stop_reason = self.stop_reason or "tableau_transport_failed"
                    await route.abort()
                finally:
                    if "response" in locals():
                        await response.dispose()
                return
            return await route.continue_(headers=headers)
        await route.continue_()

    def observe_response(self, url, status, headers, operation=""):
        if status in (401, 403, 429):
            state = {401: "authentication_required", 403: "forbidden", 429: "rate_limited"}[status]
            self.transport.access.observe(access_url(url), state, headers, operation=operation)
            if operation:
                self.access_failure = state

    def finished(self, request):
        task = asyncio.create_task(self.account(request))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def account(self, request):
        try:
            sizes = await request.sizes()
            size = sizes["responseBodySize"]
            self.transport.bytes += max(0, size)
            response = await request.response()
            if response:
                operation = (
                    self.transport.native.operation_key(request.url, request.method)
                    if self.transport.native
                    else ""
                )
                self.observe_response(request.url, response.status, response.headers, operation)
            if self.transport.bytes > self.policy.max_total_bytes:
                self.stop_reason = "browser_request_or_byte_budget"
        except Exception:
            if "browser_byte_accounting_incomplete" not in self.cleanup:
                self.cleanup.append("browser_byte_accounting_incomplete")

    async def __aenter__(self):
        if not self.transport.native:
            configure_tableau_access(self.transport, self.policy.url, self.binding)
        elif self.binding and self.binding != self.transport.native.binding:
            raise ValueError("Tableau browser uses another operation binding")
        if self.transport.native:
            gate = self.transport.access.gate(self.policy.url, self.transport.native.binding)
            if gate:
                self.access_failure = gate
                raise TableauApiError(gate, permission=True)
        if not self.transport.in_scope(self.policy.url) or not await self.transport.public_address(
            self.policy.url
        ):
            raise ValueError("tableau_view_out_of_scope_or_private")
        if not await self.discovery.robots_allowed(self.policy.url):
            raise ValueError("robots_disallow_or_unavailable")
        self.runtime = BrowserRuntime(self.mode)
        try:
            await self.runtime.__aenter__()
            self.transport.engines.add(self.runtime.selected)
            self.context = await self.transport.browser_context(
                self.runtime.browser,
                service_workers="block",
                accept_downloads=False,
                viewport={"width": 1400, "height": 1000},
            )
            self.context._magic_sockets.notice = lambda reason, url: (
                self.events.append({"reason": reason, "url": safe_url(url)})
                if len(self.events) < 100
                else None
            )
            await self.context.route("**/*", self.managed_route)
            self.context.on("requestfinished", self.finished)
            from .worker_policy import new_page

            self.page = await new_page(self.context)
            await self.page.goto(self.bridge)
            async with asyncio.timeout(max(self.timeout, 30)):
                await self.page.evaluate(SETUP, self.setup_args())
            await self.wait_ready()
            error = await self.page.evaluate("window.__magicTableau.error")
            if self.stop_reason:
                raise TableauApiError(self.stop_reason, limit=True)
            if error:
                raise TableauApiError(str(error))
            return self
        except BaseException as exc:
            await self.__aexit__(None, None, None)
            if isinstance(exc, (ValueError, asyncio.CancelledError, TimeoutError)):
                raise
            raise TableauApiError("browser_initialization_failed", limit=True) from None

    async def call(self, command, *, timeout_seconds=None, **args):
        from .tableau_inventory_bridge import INVENTORY

        if self.stop_reason:
            raise TableauApiError(self.stop_reason, limit=True)
        self.reader_calls += 1
        try:
            async with asyncio.timeout(self.timeout if timeout_seconds is None else timeout_seconds):
                outcome = await self.page.evaluate(
                    INVENTORY if command.startswith("inventory_") else INVOKE,
                    {"command": command, "args": args, "cap": self.policy.max_response_bytes},
                )
        except TimeoutError:
            raise TableauApiError(self.stop_reason or "browser_api_timeout", limit=True) from None
        except Exception:
            raise TableauApiError(self.stop_reason or "browser_api_connection_failed", limit=True) from None
        if self.stop_reason:
            raise TableauApiError(self.stop_reason, limit=True)
        if "error" in outcome:
            raise TableauApiError(**outcome["error"])
        return outcome["result"]

    async def __aexit__(self, *_):
        if self.page and not self.page.is_closed():
            try:
                async with asyncio.timeout(min(self.timeout, 5)):
                    await self.call("release")
            except Exception:
                self.cleanup.append("reader_release_unconfirmed")
        if self.context:
            try:
                await self.transport.capture_profile(self.context)
            finally:
                # Keep interception installed until closure. Removing it first
                # leaves late requests ungoverned and pending Playwright handlers
                # trying to reconfigure an already-closed context.
                await self.context.close()
                pending = list(self.route_tasks)
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                await self.context._magic_workers.close()
        if self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)
        if self.runtime:
            await self.runtime.__aexit__(None, None, None)

    def evidence(self):
        return {
            "engine": self.runtime.selected if self.runtime else "",
            "capabilities": self.runtime.notes if self.runtime else [],
            "api_calls": self.reader_calls,
            **({"access_failure": self.access_failure} if self.access_failure else {}),
            "blocked_requests": self.events,
            "cleanup": self.cleanup,
            "context_closed": self.context.is_closed() if self.context else True,
            "byte_meter": "browser_encoded_response_bodies_after_transfer; SDK result JSON checked separately",
        }
