"""Capture admitted browser EventSource messages and governed socket payloads."""

import asyncio
import hashlib
from uuid import uuid4

from .event_store import EventLimit
from .urls import safe_url


class EventCapture:
    def __init__(self, branch):
        self.b, self.e = branch, branch.e
        self.store, self.options = self.e.events, self.e.request.event_capture
        self.sessions, self.pending, self.requests, self.connections = {}, {}, {}, {}
        self.pages = {}
        self.sse_pending = set()
        self.sse_admissions = 0
        self.stopped = False
        self.close_task = None
        self.fetch = None
        if self.options.fetch_streams is not None:
            from .fetch_stream_capture import FetchStreams

            self.fetch = FetchStreams(self)
        gate = branch.context._magic_sockets
        gate.options, gate.emit = self.options, self.emit
        gate.external_connections = lambda: (
            self.sse_admissions + (self.fetch.total if self.fetch else 0),
            len(self.sse_pending) + (len(self.fetch.active) if self.fetch else 0),
        )
        gate.robots, gate.notice = self.e.discovery.robots_allowed, self.notice
        branch.context.on("page", self.created)

    def connection_budget(self):
        gate = self.b.context._magic_sockets
        external_total, external_active = gate.external_connections()
        reason = ""
        if (
            self.store.state["connections"] >= self.options.max_connections
            or external_total + gate.connections >= self.options.max_connections
        ):
            reason = "event_connection_budget"
        elif external_active + len(gate.active) >= self.options.max_active_connections:
            reason = "event_active_connection_budget"
        return reason

    def admit_sse(self, request):
        reason = self.connection_budget()
        if reason:
            self.notice(reason, request.url)
            return False
        self.sse_admissions += 1
        self.sse_pending.add(request)
        return True

    def finished(self, request):
        self.sse_pending.discard(request)

    def notice(self, reason, url):
        self.e.defer(self.b.active["action_id"], reason, url=safe_url(url))
        if reason not in {
            "socket_scope_or_address",
            "socket_subprotocol_not_declared",
            "socket_message_not_declared_read",
            "robots_disallow_or_unavailable",
        }:
            self.store.issue(reason)

    def emit(self, **event):
        if self.stopped:
            return False
        try:
            key = event["connection"]
            if event["kind"] == "open":
                if len(self.connections) >= self.options.max_connections:
                    raise EventLimit("event_connection_budget")
                self.connections[key] = {
                    **self.b.active,
                    "url": safe_url(event["url"]),
                    "url_sha256": hashlib.sha256(event["url"].encode()).hexdigest(),
                    "target_association": event.get("target_association", "not_observed"),
                    "protocol": event["protocol"],
                    **{
                        k: event[k]
                        for k in ("frame_id", "request_start_observed", "protocols_sha256")
                        if k in event
                    },
                }
            if key not in self.connections:
                raise ValueError("Event connection has no observed opening")
            self.store.append({**self.connections[key], **event})
            return True
        except (ValueError, TypeError, UnicodeError) as exc:
            reason = str(exc) if isinstance(exc, EventLimit) else "event_capture_failed"
            self.notice(reason, event.get("url", ""))
            self.e.limit_reason = reason
            if self.close_task is None:
                self.close_task = asyncio.create_task(self.b.context.close())
            return False

    def created(self, page):
        if page not in self.pending and page not in self.sessions:
            self.pending[page] = asyncio.create_task(self.attach(page))

    async def ensure(self, page):
        if page in self.pending:
            await self.pending[page]
            return
        if page in self.sessions:
            return
        self.created(page)
        await self.pending[page]

    async def attach(self, page):
        if len(self.sessions) >= self.e.request.max_targets:
            self.notice("event_target_budget", page.url)
            raise EventLimit("event_target_budget")
        session = await self.b.context.new_cdp_session(page)
        self.sessions[page] = session
        token = uuid4().hex
        self.pages[token] = page
        session.on("Network.requestWillBeSent", lambda event: self.request(token, event))
        session.on("Network.responseReceived", lambda event: self.response(token, event))
        session.on("Network.eventSourceMessageReceived", lambda event: self.message(token, event))
        session.on("Network.loadingFinished", lambda event: self.end(token, event, "response_ended"))
        session.on("Network.loadingFailed", lambda event: self.end(token, event, "response_failed"))
        await session.send("Network.enable")

    def request(self, token, event):
        if event.get("type") != "EventSource" or self.stopped:
            return
        if len(self.requests) >= self.options.max_connections:
            self.notice("event_connection_budget", event["request"]["url"])
            self.e.limit_reason = "event_connection_budget"
            return
        key = (token, event["requestId"])
        self.requests[key] = {
            "url": event["request"]["url"],
            "connection": uuid4().hex,
            "frame_id": event.get("frameId", ""),
            "opened": False,
            "ended": False,
            "context": dict(self.b.active),
        }

    def response(self, token, event):
        response = event["response"]
        if "text/event-stream" not in response.get("mimeType", "").lower():
            return
        if self.fetch and self.fetch.response_seen(token, event):
            return
        row = self.requests.get((token, event["requestId"]))
        if row is None:
            # A popup's first request can precede its Playwright page event. Its
            # HTTP route is held until Network.enable finishes, so response and
            # message events remain observable even when requestWillBeSent was missed.
            candidates = []
            for request, proof in self.b.exchanges.items():
                if (
                    request.url != response["url"]
                    or request.resource_type != "eventsource"
                    or not proof.get("admitted")
                ):
                    continue
                try:
                    if request.frame.page != self.pages[token]:
                        continue
                except Exception:
                    continue
                candidates.append(proof)
            if candidates:
                context = (
                    {k: candidates[0].get(k, "") for k in ("action_id", "phase")}
                    if len(candidates) == 1
                    else {"action_id": "", "phase": "ambiguous_request_start"}
                )
                row = {
                    "url": response["url"],
                    "connection": uuid4().hex,
                    "frame_id": event.get("frameId", ""),
                    "opened": False,
                    "ended": False,
                    "context": context,
                    "request_start_observed": False,
                }
                self.requests[token, event["requestId"]] = row
        if row is None:
            self.notice("streaming_fetch_body_not_captured", response["url"])
            return
        t = self.e.discovery.transport
        url = response["url"]
        if not t.in_scope(url) or response["status"] != 200 or t.access_gate(url, "GET"):
            self.notice("event_response_not_admitted", url)
            return
        row["url"] = url
        row["opened"] = self.emit(
            kind="open",
            connection=row["connection"],
            protocol="sse",
            url=url,
            status=response["status"],
            frame_id=row["frame_id"],
            target_association="cdp_frame_id",
            request_start_observed=row.get("request_start_observed", True),
            **row["context"],
        )

    def message(self, token, event):
        row = self.requests.get((token, event["requestId"]))
        if self.stopped or row is None or not row["opened"] or row["ended"]:
            return
        t = self.e.discovery.transport
        reason = self.b.context._magic_sockets.gate(row["url"])
        size = len(event["data"].encode())
        if reason or t.bytes + size > self.e.request.max_total_bytes:
            self.notice(reason or "captured_byte_budget", row["url"])
            self.e.limit_reason = reason or "captured_byte_budget"
            if self.close_task is None:
                self.close_task = asyncio.create_task(self.b.context.close())
            return
        t.bytes += size
        self.emit(
            kind="message",
            connection=row["connection"],
            protocol="sse",
            url=row["url"],
            payload=event["data"],
            event_id=event["eventId"],
            event_name=event["eventName"],
            monotonic_timestamp=event["timestamp"],
            **row["context"],
        )

    def end(self, token, event, reason):
        row = self.requests.get((token, event["requestId"]))
        if row and row["opened"] and not row["ended"]:
            row["ended"] = True
            self.emit(kind="end", connection=row["connection"], url=row["url"], reason=reason)

    async def wait(self):
        await asyncio.sleep(self.options.window_seconds)
        if self.close_task:
            await asyncio.gather(self.close_task, return_exceptions=True)

    async def close(self):
        if self.fetch:
            await self.fetch.close()
        await self.b.context._magic_sockets.close()
        for (token, request), row in self.requests.items():
            if row["opened"] and not row["ended"]:
                self.end(token, {"requestId": request}, "window_ended")
        self.stopped = True
        self.b.context.remove_listener("page", self.created)
        for task in list(self.pending.values()):
            if not task.done():
                task.cancel()
        if self.pending:
            await asyncio.gather(*self.pending.values(), return_exceptions=True)
        for session in self.sessions.values():
            try:
                await session.detach()
            except Exception:
                pass
