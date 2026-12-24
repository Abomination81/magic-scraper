"""Use Chromium for one admitted GET at a time, retaining the transport's response checks."""

from __future__ import annotations

import asyncio
import base64
from collections import Counter
from contextlib import asynccontextmanager, suppress
from urllib.parse import urldefrag

import httpx

from .browser_recovery import apply_redirect_cookies, recover_document
from .urls import origin
from .worker_policy import new_page


_CLOSE_TIMEOUT = 2
_FAILURE_DETAIL_TIMEOUT = 0.2
_APP_WAIT = 12
_APP_GRACE = 3
_RECENT_DELIVERY = 2
_REDIRECTS = (301, 302, 303, 307, 308)
# Chromium's response stream is decoded. The committed body is no longer chunked or compressed.
_FRAMING = {"content-encoding", "transfer-encoding", "content-length", "connection", "trailer"}


class ChromiumBlockedError(httpx.TransportError):
    """Chromium explicitly blocked the request or response."""


class DocumentTimeoutError(httpx.TimeoutException):
    """Chromium reported a timeout before HTTP response headers."""


# Only surface fixed categories. Playwright messages can contain full URLs.
_FAILURES = {
    "Failed": httpx.NetworkError,
    "Aborted": httpx.NetworkError,
    "TimedOut": DocumentTimeoutError,
    "ConnectionRefused": httpx.ConnectError,
    "ConnectionFailed": httpx.ConnectError,
    "NameNotResolved": httpx.ConnectError,
    "AddressUnreachable": httpx.ConnectError,
    "InternetDisconnected": httpx.ConnectError,
    "ConnectionClosed": httpx.ReadError,
    "ConnectionReset": httpx.ReadError,
    "ConnectionAborted": httpx.ReadError,
    "BlockedByClient": ChromiumBlockedError,
    "BlockedByResponse": ChromiumBlockedError,
    "AccessDenied": ChromiumBlockedError,
}

# A routed request may already have a more specific failure when Fetch reports
# only Failed. Match the whole code, never search a navigation message or URL.
_NET_ERRORS = {
    "net::ERR_ABORTED",
    "net::ERR_CERT_AUTHORITY_INVALID",
    "net::ERR_CERT_COMMON_NAME_INVALID",
    "net::ERR_CERT_DATE_INVALID",
    "net::ERR_CONNECTION_CLOSED",
    "net::ERR_CONNECTION_REFUSED",
    "net::ERR_CONNECTION_RESET",
    "net::ERR_CONNECTION_TIMED_OUT",
    "net::ERR_EMPTY_RESPONSE",
    "net::ERR_HTTP2_PROTOCOL_ERROR",
    "net::ERR_INVALID_RESPONSE",
    "net::ERR_NAME_NOT_RESOLVED",
    "net::ERR_NETWORK_CHANGED",
    "net::ERR_QUIC_PROTOCOL_ERROR",
    "net::ERR_SSL_PROTOCOL_ERROR",
    "net::ERR_TIMED_OUT",
}


async def _settle(*tasks):
    with suppress(TimeoutError):
        async with asyncio.timeout(_CLOSE_TIMEOUT):
            await asyncio.gather(*tasks, return_exceptions=True)


class _AppProgress:
    """Observe completed deliveries on this page without reading bodies or changing routes."""

    def __init__(self, page, url):
        self.origin = origin(url)
        self.pending = set()
        self.last_delivery = None
        page.on("request", self._started)
        page.on("requestfailed", lambda request: self.pending.discard(request))
        page.on("requestfinished", self._finished)

    def _started(self, request):
        if (
            request.method == "GET"
            and request.resource_type in ("script", "fetch", "xhr")
            and origin(request.url) == self.origin
        ):
            self.pending.add(request)

    def _finished(self, request):
        if request not in self.pending:
            return
        self.pending.remove(request)
        response = getattr(request, "existing_response", None)
        if response is not None and response.status == 200:
            self.last_delivery = asyncio.get_running_loop().time()

    def still_loading(self, now):
        return (
            bool(self.pending)
            and self.last_delivery is not None
            and now - self.last_delivery <= _RECENT_DELIVERY
        )


class ChromiumDocuments:
    """One isolated cookie jar per scrape. Only accepted HTML can reach the renderer."""

    def __init__(self, runtime, transport):
        self.runtime = runtime
        self.transport = transport
        self.context = self.page = self.session = self.navigation = None
        self.dom_read = self.body_read = self.failure_read = None
        self.timeout_error = "DocumentSetupTimeoutError"
        self.failed_body_response: tuple[int, dict[str, str]] | None = None
        self.pending = None
        self.resource_handler = None
        self.started = False
        self.fragment = ""
        self.requests = 0
        self.committed = 0
        self.retryable_failure = False
        self.failure_reason: str | None = None
        self._document_request = None
        self.http_origin = ""
        self.http_requests = 0
        self.recovery_headers = {}
        self.retried_errors = Counter()
        self.script_errors = Counter()
        self.app_readiness = Counter()
        self.empty_app_root = ""
        self._app_progress = None
        self.render_deadline = None
        self.length_checks = Counter()

    async def prepare_protocol_retry(self, url):
        """Use the ordinary HTTP/1.1 client on a first, anonymous HTTP/2 failure only."""
        transport = self.transport
        if (
            self.failure_reason == "net::ERR_HTTP2_PROTOCOL_ERROR"
            and self.requests == 1
            and self.committed == 0
            and self.context is not None
            and transport.owns_client
            and not (transport.profile or transport.native or transport.policy.access_profile)
            and not self.headers
            and url.startswith("https://")
            and urldefrag(url).url == self.url
        ):
            # Never switch transports in a browser session with existing state.
            with suppress(Exception):
                async with asyncio.timeout(min(_CLOSE_TIMEOUT, transport.policy.timeout)):
                    if not await self.context.cookies():
                        self.http_origin = origin(url)

    def _script_error(self, error):
        # Page-controlled messages, stacks and custom exception names can contain URLs and secrets.
        name = getattr(error, "name", None)
        if name not in ("TypeError", "ReferenceError", "SyntaxError", "RangeError", "URIError"):
            name = "Error"
        self.script_errors[name] += 1

    async def _route(self, route):
        req = route.request
        if not self.started and req.resource_type == "document" and req.method == "GET":
            self.started = True
            if httpx.URL(req.url) == httpx.URL(self.url) and req.frame == self.page.main_frame:
                self.requests += 1
                self._document_request = req
                if self.headers:
                    return await route.continue_(headers={**req.headers, **self.headers})
                return await route.continue_()
        if self.resource_handler is not None:
            return await self.resource_handler(route)
        return await route.abort()

    def _network_reason(self, fallback: str) -> str:
        # Observe only the admitted main request, before page.close() can abort it.
        code = getattr(self._document_request, "failure", None)
        return code if isinstance(code, str) and code in _NET_ERRORS else fallback

    async def _failed_request_reason(self, event):
        reason = self._network_reason("Failed")
        if (
            reason != "Failed"
            or not event.get("requestId")
            or event.get("responseStatusCode") is not None
            or event.get("responseHeaders")
            or self._document_request is None
            or self.navigation.done()
        ):
            return reason
        # Fetch pauses the error itself. Let Chromium deliver the same failed
        # GET to Playwright before closing the tab, without issuing a new GET.
        self.failure_read = asyncio.create_task(
            self.session.send("Fetch.continueRequest", {"requestId": event["requestId"]})
        )
        await asyncio.wait((self.failure_read, self.navigation), timeout=_FAILURE_DETAIL_TIMEOUT)
        return self._network_reason("Failed")

    async def _setup_page(self):
        if self.context is None:
            self.context = await self.transport.browser_context(
                self.runtime.browser,
                service_workers="block",
                accept_downloads=False,
                java_script_enabled=True,
                user_agent=self.transport.client.headers["user-agent"],
            )
            await self.context.route("**/*", self._route)
        self.page = await new_page(self.context)
        self.session = await self.context.new_cdp_session(self.page)
        # Pause before Chromium can follow a redirect, execute a script or consume a download.
        await self.session.send(
            "Fetch.enable", {"patterns": [{"resourceType": "Document", "requestStage": "Response"}]}
        )

    async def _begin(self, url, headers):
        await self.close_page()
        self.url, self.headers, self.started = url, headers, False
        # Chromium can finish creating a context or tab after the caller times out.
        # Collect the handles for cleanup without starting a late navigation.
        setup = asyncio.create_task(self._setup_page())
        try:
            await asyncio.shield(setup)
        except (asyncio.CancelledError, Exception):
            await _settle(setup)
            if self.page is None:
                # A failed initializer can leave an untracked tab or incomplete routes.
                with suppress(Exception):
                    await self._close_context()
            raise

        response = asyncio.get_running_loop().create_future()

        def paused(event):
            if response.done():
                return
            # A deadline can interrupt the waiter after this callback. Preserve
            # both HTTP responses and explicit Chromium blocks before waking it.
            if event.get("responseStatusCode"):
                self.timeout_error = "DocumentBodyTimeoutError"
                self.pending = event
            elif reason := event.get("responseErrorReason"):
                self.timeout_error = _FAILURES.get(reason, httpx.NetworkError).__name__
                self.failure_reason = reason if reason in _FAILURES else "Unknown"
                self.retryable_failure = not event.get("responseHeaders") and reason in {
                    "ConnectionClosed",
                    "ConnectionReset",
                    "ConnectionFailed",
                    "Failed",
                    "TimedOut",
                }
            response.set_result(event)

        target = url + ("#" + self.fragment if self.fragment else "")
        self.timeout_error = "DocumentResponseTimeoutError"
        self.session.on("Fetch.requestPaused", paused)
        try:
            self.navigation = asyncio.create_task(self.page.goto(target, wait_until="commit", timeout=0))
            await asyncio.wait((self.navigation, response), return_when=asyncio.FIRST_COMPLETED)
        finally:
            self.session.remove_listener("Fetch.requestPaused", paused)
        if not response.done():
            self.failure_reason = self._network_reason("NavigationEnded")
            raise httpx.NetworkError("Chromium navigation ended without an HTTP response")
        self.pending = response.result()
        if reason := self.pending.get("responseErrorReason"):
            if self.failure_reason == "Failed":
                self.failure_reason = await self._failed_request_reason(self.pending)
            raise _FAILURES.get(reason, httpx.NetworkError)("Chromium document request failed")
        if not self.pending.get("responseStatusCode"):
            raise httpx.RemoteProtocolError("Missing HTTP response status")
        return self.pending

    async def _body(self, event, body: bytearray):
        if event["responseStatusCode"] in (*_REDIRECTS, 204, 205, 304):
            return b""
        session = self.session
        handle = (await session.send("Fetch.takeResponseBodyAsStream", {"requestId": event["requestId"]}))[
            "stream"
        ]
        policy = self.transport.policy
        try:
            while True:
                # Another in-flight read can spend the shared budget between chunks.
                cap = min(policy.max_response_bytes, self.transport._remaining_bytes())
                if len(body) > cap:
                    break
                part = await session.send(
                    "IO.read", {"handle": handle, "size": min(65536, cap + 1 - len(body))}
                )
                data = part["data"]
                body.extend(base64.b64decode(data) if part.get("base64Encoded") else data.encode())
                if part["eof"]:
                    break
        finally:
            # A failed close must not replace a read error or keep cancellation
            # waiting on a protocol call after the page has gone away.
            with suppress(Exception):
                async with asyncio.timeout(_CLOSE_TIMEOUT):
                    await session.send("IO.close", {"handle": handle})
        if len(body) <= cap and 200 <= event["responseStatusCode"] < 300:
            self._check_length(event, len(body))
        return bytes(body)

    def _check_length(self, event, size):
        # CDP may return EOF on a broken connection. Only unencoded bodies
        # with a declared length can be checked against the decoded bytes.
        headers = {h["name"].lower(): h["value"] for h in event.get("responseHeaders", [])}
        length = headers.get("content-length", "").strip()
        if headers.get("content-encoding", "").strip().lower() not in ("", "identity"):
            outcome = "unverified_encoded"
        elif "transfer-encoding" in headers or not length.isdecimal():
            outcome = "unverified_no_length"
        elif (length.lstrip("0") or "0") == str(size):
            outcome = "matched"
        else:
            self.length_checks["mismatched"] += 1
            raise httpx.RemoteProtocolError("Incomplete Chromium document")
        self.length_checks[outcome] += 1

    def _capture_deadline(self):
        # Read only synchronous state from the admitted GET. Closing the page
        # can replace the original failure with ERR_ABORTED.
        request = self._document_request
        if request is None or self.timeout_error == ChromiumBlockedError.__name__:
            return
        # Either property can become unreadable independently at page teardown.
        # Keep a known status even if the headers are already unavailable.
        detached = False
        try:
            response = getattr(request, "existing_response", None)
            status = getattr(response, "status", None)
            if isinstance(status, int) and 100 <= status <= 599:
                self.failed_body_response = status, {}
                for name, value in response.headers.items():
                    if name.lower() in ("retry-after", "cf-mitigated"):
                        self.failed_body_response[1][name.lower()] = value
            elif response is not None:
                detached = True
        except Exception:
            detached = True

        try:
            code = getattr(request, "failure", None)
        except Exception:
            detached = True
            code = None
        if not isinstance(code, str):
            code = None
        block = {
            "net::ERR_BLOCKED_BY_CLIENT": "BlockedByClient",
            "net::ERR_BLOCKED_BY_RESPONSE": "BlockedByResponse",
            "net::ERR_ACCESS_DENIED": "AccessDenied",
            "net::ERR_NETWORK_ACCESS_DENIED": "AccessDenied",
        }.get(code)
        if not block and self.failed_body_response is None and not detached:
            if self.failure_reason in (None, "Failed") and code in _NET_ERRORS:
                self.failure_reason = code
            return

        # A response timeout alone permits a retry. Revoke both retry signals
        # unless we can establish that the GET failed before headers.
        self.retryable_failure = False
        self.failure_reason = block
        if block:
            self.timeout_error = ChromiumBlockedError.__name__
        elif self.failed_body_response is not None:
            self.timeout_error = "DocumentBodyTimeoutError"
        else:
            self.timeout_error = "DocumentDetachedTimeoutError"

    @asynccontextmanager
    async def stream(self, method, url, *, headers, follow_redirects, **kwargs):
        """Adapt the paused response to the bounded Transport reader. No second GET."""
        self.failed_body_response = None
        self.retryable_failure = False
        self.failure_reason = None
        if method != "GET" or follow_redirects or kwargs:
            raise ValueError("Browser navigation requires a single GET")
        self.timeout_error = "DocumentSetupTimeoutError"
        # The previous, accepted redirect may switch the next hop back to Chromium.
        # Let the browser enforce the issuing host and path before either handoff.
        if self.http_origin and (cookies := self.recovery_headers.pop("set-cookie", None)):
            try:
                await apply_redirect_cookies(self.context, self.url, cookies)
            except Exception as exc:
                raise httpx.TransportError("Document cookies unavailable") from exc
        if self.http_origin and self.http_origin == origin(url):
            # Transport still bounds the read and evaluates every response, including redirects.
            async with recover_document(self, urldefrag(url).url) as response:
                yield response
            return
        self.http_origin = ""
        buffered = bytearray()
        reader = None
        try:
            event = await self._begin(urldefrag(url).url, headers)
            # Cancelling an in-flight CDP read strands its protocol future.
            # Let page closure settle it, then collect its result in close_page.
            reader = self.body_read = asyncio.create_task(self._body(event, buffered))
            body = await asyncio.shield(reader)
            self.body_read = None
            pairs = [
                (h["name"], h["value"])
                for h in event.get("responseHeaders", [])
                if h["name"].lower() not in _FRAMING
            ]
            response = httpx.Response(
                event["responseStatusCode"],
                headers=httpx.Headers(pairs, encoding="latin-1"),
                content=body,
                request=httpx.Request(method, url, headers=headers),
            )
        except (asyncio.CancelledError, Exception) as exc:
            # Preserve access decisions even if reading the body or converting
            # the headers fails. Closing the page clears the paused response.
            if self.pending and self.pending.get("responseStatusCode"):
                policy_headers = {
                    h["name"].lower(): h["value"]
                    for h in self.pending.get("responseHeaders", [])
                    if h["name"].lower() in ("retry-after", "cf-mitigated")
                }
                self.failed_body_response = self.pending["responseStatusCode"], policy_headers
            else:
                self._capture_deadline()
            error = httpx.ReadError if self.body_read else httpx.TransportError

            def charge_interrupted(_reader):
                if buffered:
                    remaining = max(0, self.transport._remaining_bytes())
                    self.transport.bytes += min(
                        len(buffered), self.transport.policy.max_response_bytes, remaining
                    )

            try:
                await self.close_page()
            finally:
                # A second cancellation can leave the shielded reader running after close.
                if reader is not None and not reader.done():
                    reader.add_done_callback(charge_interrupted)
                else:
                    charge_interrupted(reader)
            if isinstance(exc, (asyncio.CancelledError, TimeoutError, ChromiumBlockedError)):
                raise
            if self.timeout_error == ChromiumBlockedError.__name__:
                raise ChromiumBlockedError("Chromium document request blocked") from exc
            if isinstance(exc, httpx.TransportError):
                raise
            raise error("Chromium document unavailable") from exc
        buffered.clear()
        yield response

    async def prepare_render(self):
        if self.http_origin:
            # The normal render interceptor serves the admitted body locally. Never
            # continue the navigation to the network for another document GET.
            self.started = True
            self.page = await new_page(self.context)
        return self.page

    async def commit(self, source, handler):
        # A challenge document still has its paused response; committing it
        # resumes the navigation so Chromium executes the live page.
        if (
            (self.pending is None and not self.http_origin)
            or source.state not in ("accessible", "challenge")
            or not (
                200 <= source.status_code < 300
                or (source.state == "challenge" and source.status_code in (403, 503))
            )
        ):
            raise ValueError("Expected an admitted document")
        self.resource_handler = handler
        self.page.on("pageerror", self._script_error)
        if self.empty_app_root and source.state == "accessible" and self.transport.policy.timeout > _APP_WAIT:
            self._app_progress = _AppProgress(self.page, source.url)
        if self.http_origin:
            target = self.url + ("#" + self.fragment if self.fragment else "")
            await self.page.goto(target, wait_until="commit", timeout=30_000)
            self.committed += 1
            await self.page.wait_for_load_state("domcontentloaded", timeout=30_000)
            return
        headers = [
            h
            for h in self.pending.get("responseHeaders", [])
            if h["name"].lower() not in _FRAMING | {"content-type", "content-disposition"}
        ]
        headers.append({"name": "Content-Type", "value": "text/html; charset=utf-8"})
        await self.session.send(
            "Fetch.fulfillRequest",
            {
                "requestId": self.pending["requestId"],
                "responseCode": source.status_code,
                "responseHeaders": headers,
                "body": base64.b64encode(source.body.encode()).decode("ascii"),
            },
        )
        self.pending = None
        # Playwright still controls all later requests. A second response pause
        # can strand an aborted subframe or script navigation in Chromium.
        await self.session.send("Fetch.disable")
        await asyncio.shield(self.navigation)
        self.committed += 1
        # Leave time for the caller to inspect an already committed DOM when
        # third-party scripts prevent DOMContentLoaded from completing.
        await self.page.wait_for_load_state("domcontentloaded", timeout=30_000)

    async def _wait_for_app(self, root_id):
        """An idle connection can precede a delayed application render."""
        from playwright.async_api import TimeoutError as BrowserTimeout

        clock = asyncio.get_running_loop().time
        start = clock()
        budget = min(_APP_WAIT + _APP_GRACE, self.transport.policy.timeout)
        if self.render_deadline is not None:
            # Reserve time for the DOM snapshot and extraction.
            budget = min(budget, self.render_deadline - start - 3)
            if budget <= 0:
                self.app_readiness["budget_exhausted"] += 1
                return

        async def wait(seconds):
            with suppress(BrowserTimeout):
                return await self.page.wait_for_function(
                    """id => {
                        const root = document.getElementById(id);
                        if (!root) return Boolean(document.body?.innerText.trim());
                        if (root.getAttribute("aria-busy") === "true") return false;
                        return Boolean(root.innerText?.trim() ||
                            root.querySelector('[itemprop="price"],[data-sku][data-price],table tbody tr'));
                    }""",
                    arg=root_id,
                    polling=150,
                    timeout=seconds * 1000,
                )

        # Only consider work already pending when the renderer handed off the page.
        progress = self._app_progress
        if progress and not progress.pending:
            progress = None
        handle = await wait(min(_APP_WAIT, budget))
        if handle is None and progress:
            now = clock()
            grace = budget - max(_APP_WAIT, now - start)
            if grace > 0 and progress.still_loading(now):
                handle = await wait(grace)
        if handle is None:
            self.app_readiness["timed_out"] += 1
        else:
            self.app_readiness["ready"] += 1
            await handle.dispose()

    async def content(self):
        # Both operations can be waiting on the renderer when the caller times
        # out. Keep the active protocol call alive until close_page settles it.
        if self.empty_app_root:
            root_id, self.empty_app_root = self.empty_app_root, ""
            self.dom_read = asyncio.create_task(self._wait_for_app(root_id))
            await asyncio.shield(self.dom_read)
        self.dom_read = asyncio.create_task(self.page.content())
        return await asyncio.shield(self.dom_read)

    async def close_page(self):
        self.recovery_headers = {}
        self.resource_handler = None
        self._app_progress = None
        if self.page:
            # Closing cancels uncommitted responses, including denied requests and redirects.
            try:
                async with asyncio.timeout(_CLOSE_TIMEOUT):
                    await self.page.close()
            except Exception:
                # Never reuse a context that may still have a live previous page.
                with suppress(Exception):
                    await self._close_context()
        tasks = [
            task
            for task in (self.navigation, self.body_read, self.dom_read, self.failure_read)
            if task is not None
        ]
        if tasks:
            await _settle(*tasks)
        self._document_request = None
        self.page = self.session = self.pending = self.navigation = None
        self.body_read = self.dom_read = self.failure_read = None

    async def close(self):
        await self.close_page()
        await self._close_context()

    async def _close_context(self):
        if self.context:
            context, self.context = self.context, None
            # The runtime owns the browser and can still shut it down if the
            # context or a worker session stops responding.
            try:
                with suppress(TimeoutError):
                    async with asyncio.timeout(_CLOSE_TIMEOUT):
                        await context.close()
            finally:
                with suppress(TimeoutError):
                    async with asyncio.timeout(_CLOSE_TIMEOUT):
                        await context._magic_workers.close()
