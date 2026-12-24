"""Manage one browser context and its action-linked network evidence."""

from __future__ import annotations

import asyncio
import hashlib
import time

from ..browser import exchange_headers, ingest_exchange
from ..discovery import WRITE
from ..models import utcnow
from ..transport import classify
from ..ui_dom import MUTATION_CLOCK
from ..urls import digest, safe_url
from .policy import LimitReached, post_is_read


class Branch:
    def __init__(self, explorer, browser):
        self.e = explorer
        self.browser = browser
        self.context = self.page = None
        self.targets = None
        self.files = None
        self.download_gate = None
        self.native = None
        self.events = None
        self.native_owners = {}
        # Plain popup discovery can use native HTTP admission directly, avoiding
        # Chromium's document.write/opener interception mismatch. File and event
        # capture retain their existing request/response correlation contracts.
        self.native_admission = (
            explorer.request.discover_popups
            and not explorer.request.capture_browser_files
            and explorer.request.event_capture is None
        )
        self.pending = set()
        self.tasks = set()
        self.exchanges = {}
        self.active = {"action_id": "", "phase": "navigation"}
        self.last_network = time.monotonic()

    async def __aenter__(self):
        self.context = await self.e.discovery.transport.browser_context(
            self.browser,
            service_workers="block",
            accept_downloads=self.e.request.capture_browser_files,
            viewport={"width": 1280, "height": 800},
        )

        def socket_notice(reason, url):
            self.e.defer(self.active["action_id"], reason, url=url)
            self.e.discovery.capture_incomplete = True

        self.context._magic_sockets.notice = socket_notice
        await self.context.add_init_script(MUTATION_CLOCK)
        if not self.native_admission:
            await self.context.route("**/*", self.route)
        self.context.on("request", self.request_started)
        self.context.on("requestfinished", self.request_finished)
        self.context.on("requestfailed", self.request_finished)
        self.context.on("response", self.response)
        from ..worker_policy import new_page

        self.page = await new_page(self.context)
        self.page.set_default_timeout(self.e.request.timeout * 1000)
        if self.e.request.event_capture is not None:
            from ..event_capture import EventCapture

            self.events = EventCapture(self)
            await self.events.ensure(self.page)
        if self.e.request.discover_popups:
            from ..ui_targets import BrowserTargets

            self.targets = BrowserTargets(self)
        if self.e.request.capture_browser_files:
            from ..browser_files import BrowserFiles

            self.files = BrowserFiles(self)
        if self.e.request.capture_browser_files or self.events or self.native_admission:
            from ..browser_download_gate import DownloadGate
            from ..browser_download_gate import native_owner

            await native_owner(self.context, None, self.native_owners)

            try:
                if self.e.request.native_downloads is not None:
                    from ..native_downloads import NativeDownloads

                    self.native = NativeDownloads(self)
                fetch = self.events.fetch if self.events else None
                if fetch:
                    await fetch.start()
                self.download_gate = await DownloadGate(
                    self.browser,
                    self.native_download,
                    self.native_response if self.native or fetch else None,
                    max_pending=min(
                        [
                            v
                            for v in (
                                self.native.options.max_pending_events if self.native else None,
                                fetch.options.max_pending_events if fetch else None,
                            )
                            if v is not None
                        ],
                        default=None,
                    ),
                    overflow=self.native_overflow if self.native else self.stream_overflow if fetch else None,
                    observe=fetch.request if fetch else None,
                    admit_all=self.native_admission,
                ).start()
            except BaseException:
                await self.__aexit__(None, None, None)
                raise
        return self

    async def native_response(self, event):
        if self.native:
            await self.native.response(event)
        if self.events and self.events.fetch:
            await self.events.fetch.response(event)

    async def stream_overflow(self):
        self.events.fetch.fail("stream_pending_event_budget", self.e.request.url)
        if self.events.close_task:
            await self.events.close_task

    async def native_download(self, route):
        from ..browser_download_gate import native_owner

        req = route.request
        frame = route.event.get("frameId")
        req.owner = self.native_owners.get(frame)
        if req.owner is not None and req.owner.is_closed():
            req.owner = None
        # The first document can precede its Playwright Page. Attaching another
        # session while that navigation is paused can deadlock initialization.
        # Later data requests require the actual frame-to-page association.
        if req.owner is None and not (
            self.native_admission and route.event.get("resourceType") == "Document"
        ):
            req.owner = await native_owner(self.context, frame, self.native_owners)
        ordinary = (
            self.native_admission
            and route.event.get("networkId")
            and not route.event.get("redirectedRequestId")
        )
        if ordinary:
            # Playwright observes the actual Network request without owning its
            # interception. Keep the separate Fetch admission proof out of the
            # network inventory: Chromium may attribute a generated popup's
            # Fetch event to its opener, unlike its Network event.
            self.exchanges[req] = {"url": safe_url(req.url), "method": req.method, **self.active}
        else:
            self.request_started(req)
        try:
            if req not in self.exchanges:
                await route.abort()
                return
            if ordinary and req.owner is None and route.event.get("resourceType") != "Document":
                self.exchanges[req]["blocked"] = "native_request_owner_unavailable"
                self.e.defer(
                    self.active["action_id"], "native_request_owner_unavailable", url=safe_url(req.url)
                )
                await route.abort()
                return
            self.exchanges[req]["interception"] = (
                "browser_fetch_admission"
                if self.native_admission
                and route.event.get("networkId")
                and not route.event.get("redirectedRequestId")
                else "browser_fetch_redirect"
                if route.event.get("networkId")
                else "browser_fetch_without_network_id"
            )
            capture_native = self.native and (
                not route.event.get("networkId") or route.event.get("redirectedRequestId")
            )
            if capture_native:
                req.native_receipt = self.native.started(route.event, req, self.exchanges[req])
            await self.route(route)
            if capture_native:
                self.native.admitted(route.event, self.exchanges[req])
            reason = self.exchanges[req].get("blocked")
            if ordinary and reason:
                self.e.network.append(dict(self.exchanges[req]))
            if reason in {"request_budget", "captured_byte_budget"}:
                self.e.limit_reason = reason
                raise LimitReached(reason)
        finally:
            self.request_finished(req)

    async def finish_files(self):
        from ..browser_download_gate import native_owner

        await native_owner(self.context, None, self.native_owners)
        try:
            await self.download_gate.wait()
            if self.native:
                await self.native.normal.wait()
        except Exception:
            await self.files.wait()  # Preserve other files which completed successfully.
            raise
        try:
            await self.files.wait()
        except Exception:
            if self.native and (failure := self.native.failure()) is not None:
                raise failure from None
            raise
        if self.native and (failure := self.native.failure()) is not None:
            raise failure
        if (failure := self.files.failure()) is not None:
            raise failure

    async def native_overflow(self):
        self.e.limit_reason = "native_pending_event_budget"
        await self.context.close()

    def request_started(self, request):
        self.e.network_events_this_run += 1
        if (
            self.e.network_events_this_run > self.e.request.max_requests * 2
            or len(self.e.network) >= self.e.request.max_network_events
        ):
            self.e.limit_reason = (
                "network_event_storage_budget"
                if len(self.e.network) >= self.e.request.max_network_events
                else "browser_request_event_budget"
            )
            task = asyncio.create_task(self.context.close())
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
            return
        self.pending.add(request)
        self.last_network = time.monotonic()
        record = {
            "url": safe_url(request.url),
            "method": request.method,
            "resource_type": request.resource_type,
            **self.active,
            "at": utcnow(),
        }
        self.exchanges[request] = record
        if getattr(self.e, "renewal", None):
            self.e.renewal.context(request, record)
        if self.targets:
            self.targets.request(request, record)
        if len(self.e.network) - self.e.network_offset < self.e.request.max_requests * 2:
            self.e.network.append(record)

    def request_finished(self, request):
        if self.events:
            self.events.finished(request)
        self.pending.discard(request)
        self.last_network = time.monotonic()

    async def route(self, route):
        req, d, policy = route.request, self.e.discovery, self.e.request
        reason = ""
        if req.url.startswith(("data:", "blob:")):
            await route.continue_()
            return
        owner = None
        try:
            owner = req.frame.page
        except Exception:
            # Initial popup navigation precedes Playwright's page/frame object.
            # Browser-level worker admission is already installed. The page event
            # attaches its observer; later data requests must have an actual owner.
            if not (hasattr(req, "owner") or req.resource_type == "document" and req.is_navigation_request()):
                self.e.defer(self.active["action_id"], "worker_target_admission_unavailable")
                await route.abort()
                return
        if owner is not None:
            await self.context._magic_workers.ensure(owner)
        else:
            await self.context._magic_workers.ensure_targets()
        if not d.transport.in_scope(req.url) or not await d.transport.public_address(req.url):
            reason = "request_scope_or_address"
        elif WRITE.search(req.url):
            reason = "potential_write_route"
        elif d.transport.access_gate(req.url, req.method, req.post_data):
            reason = "access:" + d.transport.access_gate(req.url, req.method, req.post_data)
        elif req.method not in ("GET", "HEAD", "OPTIONS") and not post_is_read(req, policy):
            reason = "non_read_request_not_enabled"
        elif d.transport.requests >= policy.max_requests:
            reason = "request_budget"
        elif d.transport.bytes >= policy.max_total_bytes:
            reason = "captured_byte_budget"
        elif not await d.robots_allowed(req.url):
            reason = "robots_disallow_or_unavailable"
        if not reason and d.transport.requests >= policy.max_requests:
            reason = "request_budget"
        if reason:
            self.exchanges.setdefault(req, {"url": safe_url(req.url)})["blocked"] = reason
            self.e.defer(self.active["action_id"], reason, url=safe_url(req.url))
            await route.abort()
            return
        if self.events and owner is not None:
            try:
                await self.events.ensure(owner)
            except Exception:
                self.events.notice("event_target_capture_unavailable", req.url)
                await route.abort()
                return
        if self.events and req.resource_type == "eventsource" and not self.events.admit_sse(req):
            await route.abort()
            return
        d.transport.requests += 1
        self.exchanges.setdefault(req, {"url": safe_url(req.url), **self.active})["admitted"] = True
        if policy.delay:
            await asyncio.sleep(policy.delay)
        if hasattr(req, "native_receipt"):
            req.native_receipt["admitted"] = True
        elif self.native and req in self.exchanges:
            self.exchanges[req]["admitted"] = True
        await route.continue_()

    def response(self, response):
        record = self.exchanges.get(response.request, {**self.active})
        if self.targets:
            self.targets.request(response.request, record)
        record["status"] = response.status
        if self.native:
            self.native.normal.start(response, record)
        task = asyncio.create_task(self.collect(response, record))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def collect(self, response, record):
        try:
            if self.files and "attachment" in response.headers.get("content-disposition", "").lower():
                return
            content_type = response.headers.get("content-type", "")
            from ..api_documents import yaml_document

            is_json = response.request.resource_type in ("xhr", "fetch") and (
                "json" in content_type or yaml_document(response.url, content_type)
            )
            is_document = response.request.resource_type == "document"
            if not is_json and not is_document:
                return
            length = response.headers.get("content-length", "")
            if length.isdigit() and int(length) > self.e.request.max_response_bytes:
                self.e.defer(
                    record.get("action_id", ""), "json_response_size_limit", url=safe_url(response.url)
                )
                return
            body = await response.text()
            size = len(body.encode())
            self.e.discovery.transport.bytes += size
            if (
                size > self.e.request.max_response_bytes
                or self.e.discovery.transport.bytes > self.e.request.max_total_bytes
            ):
                self.e.defer(
                    record.get("action_id", ""), "json_response_byte_budget", url=safe_url(response.url)
                )
                return
            record["body_hash"] = hashlib.sha256(body.encode()).hexdigest()
            access = classify(response.status, body, content_type, response.headers)
            self.e.discovery.transport.access.observe(response.url, access, response.headers)
            if access != "accessible":
                record["access_state"] = access
                self.e.defer(record.get("action_id", ""), "access:" + access, url=safe_url(response.url))
            if not is_json:
                if is_document and access == "accessible":
                    from ..api_declarations import inspect_json_text, inspect_yaml

                    if yaml_document(response.url, content_type):
                        inspect_yaml(self.e.discovery, body, response.url, "", record["body_hash"])
                    elif "json" in content_type:
                        inspect_json_text(self.e.discovery, body, response.url, "", record["body_hash"])
                return
            source = response.request.frame.url
            generated = self.native_admission and not source.startswith(("http://", "https://"))
            if self.targets and not source.startswith(("http://", "https://")):
                source = await response.request.frame.evaluate("document.baseURI")
            if not source.startswith("http"):
                source = self.e.request.url
            if generated:
                # Chromium can misattribute extra-info events from document.write
                # popups. Preserve observed headers and make the missing part
                # explicit; all_headers can wait forever on this known path.
                headers = response.request.headers
                record["request_headers_complete"] = False
                record["response_headers_complete"] = False
                self.e.defer(
                    record.get("action_id", ""), "request_headers_incomplete", url=safe_url(response.url)
                )
                self.e.defer(
                    record.get("action_id", ""), "response_headers_incomplete", url=safe_url(response.url)
                )
            else:
                headers = await response.request.all_headers()
            op = ingest_exchange(
                self.e.discovery,
                response.url,
                response.request.method,
                response.status,
                body,
                request_body=response.request.post_data or "",
                request_headers=headers,
                source=source,
                action="ui:" + record.get("action_id", "navigation") + ":" + record.get("phase", ""),
                content_type=content_type,
                # The response array also depends on the same missing Chromium
                # extra-info event. Do not lose an already captured body waiting
                # for optional headers that cannot complete on generated targets.
                response_headers=[] if generated else await exchange_headers(response, self.e.discovery),
                exchange_request_headers=[]
                if generated
                else await exchange_headers(response.request, self.e.discovery),
            )
            if op:
                record["operation_id"] = op.id
                if op.request_ref:
                    record["request_ref"] = op.request_ref
                action_node = self.e.action_nodes.get(record.get("action_id"))
                if action_node:
                    self.e.discovery.graph.link(action_node, digest("api|" + op.id), "triggers_request")
        except Exception as exc:
            self.e.defer(record.get("action_id", ""), "response_capture:" + type(exc).__name__)

    async def settle(self):
        if self.events:
            await self.events.wait()
        started = time.monotonic()
        timeout = (
            max(self.e.request.settle_timeout, self.e.request.max_target_wait_seconds)
            if self.targets
            else self.e.request.settle_timeout
        )
        if self.files:
            timeout = max(timeout, self.e.request.max_browser_event_wait_seconds + 0.05)
        loading = False
        while time.monotonic() - started < timeout:
            await asyncio.sleep(0.05)
            if self.targets:
                loading = await self.targets.loading()
            quiet_deadline = max(
                self.e.request.settle_timeout,
                self.e.request.max_browser_event_wait_seconds if self.files else 0,
            )
            if not loading and time.monotonic() - started >= quiet_deadline:
                break
            try:
                age = (
                    await self.targets.settle_age()
                    if self.targets
                    else await self.page.evaluate("performance.now()-(window.__magicLastMutation||0)")
                )
            except Exception:
                continue
            if (
                not self.pending
                and not self.tasks
                and not loading
                and (
                    not self.files
                    or time.monotonic() - started >= self.e.request.max_browser_event_wait_seconds
                )
                and age >= self.e.request.settle_ms
                and time.monotonic() - self.last_network >= self.e.request.settle_ms / 1000
            ):
                if self.files:
                    await self.finish_files()
                return
        if loading:
            raise LimitReached("target_navigation_budget")
        self.e.defer(self.active["action_id"], "settle_window_exhausted")
        if self.tasks:
            await asyncio.wait(list(self.tasks), timeout=min(1, self.e.request.timeout))
        if self.files:
            await self.finish_files()

    async def __aexit__(self, *_):
        if self.events:
            await self.events.close()
        elif self.context and hasattr(self.context, "_magic_sockets"):
            await self.context._magic_sockets.close()
        if self.native:
            await self.native.normal.close()
        if self.files:
            await self.files.close()
        if self.targets:
            await self.targets.close()
        for task in list(self.tasks):
            task.cancel()
        if self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)
        if self.context:
            try:
                await self.e.discovery.transport.capture_profile(self.context)
            finally:
                try:
                    # Keep admission installed until the context is gone. An
                    # EventSource reconnect can run between unroute and close.
                    await self.context.close()
                finally:
                    if hasattr(self.context, "_magic_workers"):
                        await self.context._magic_workers.close()
                    if self.download_gate:
                        await self.download_gate.close()
                    if self.native:
                        self.native.closed()
