"""Admit sockets before connection; page application messages need exact read grants."""

import asyncio
import hashlib
import time
from uuid import uuid4

from .event_spec import EventCaptureOptions, socket_urls
from .urls import safe_url


async def deny_sockets(context):
    from .worker_policy import install as install_workers

    workers = await install_workers(context, context.browser)
    context._magic_policy_notices = []

    def notice(reason, url):
        if len(context._magic_policy_notices) < 100:
            context._magic_policy_notices.append({"reason": reason, "url": safe_url(url)})

    workers.notice = lambda url: notice("worker_network_not_governed", url)

    async def deny(route):
        notice("socket_read_not_declared_for_session_preparation", route.url)
        await route.close(code=1008, reason="Socket access requires a governed context")

    await context.route_web_socket("**/*", deny)


class SocketPolicy:
    def __init__(self, context, transport):
        from .discovery import Discovery

        self.context, self.t = context, transport
        self.options = EventCaptureOptions()
        self.robots = Discovery(transport.policy, transport=transport).robots_allowed
        self.emit = lambda **event: True
        self.notice = lambda reason, url: None
        self.external_connections = lambda: (0, 0)
        self.active, self.tasks = {}, set()
        self.connections = self.messages = self.received = 0
        self.started = time.monotonic()
        self.closed = False

    def task(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def gate(self, url):
        p = self.t.profile
        if self.closed or self.t.closed:
            return "socket_context_closed"
        if p and p.data["expires_at"] <= time.time():
            return "access:profile_expired"
        reason = self.t.access_gate(url, "GET")
        if reason:
            return "access:" + reason
        if self.t.bytes >= self.t.policy.max_total_bytes:
            return "captured_byte_budget"
        if time.monotonic() - self.started >= getattr(self.t.policy, "max_seconds", 120):
            return "socket_time_budget"
        return ""

    def connection_budget(self):
        external_total, external_active = self.external_connections()
        return (
            self.connections + external_total >= self.options.max_connections
            or len(self.active) + external_active >= self.options.max_active_connections
        )

    def notify(self, reason, url):
        self.notice(reason, safe_url(url))
        if len(self.t.socket_events) < 100:
            self.t.socket_events.append({"reason": reason, "url": safe_url(url)})

    def record(self, **event):
        try:
            return self.emit(**event)
        except Exception:
            self.notify("event_capture_failed", event.get("url", ""))
            return False

    def halt(self, key, reason):
        row = self.active.get(key)
        if row and not row.get("closing"):
            row["closing"] = True
            self.task(self.finish(key, reason))

    async def route(self, ws):
        url, http, reason = ws.url, "", ""
        try:
            url, http = socket_urls(url)
            protocols = list(ws.protocols)
            protocol_hashes = [hashlib.sha256(p.encode()).hexdigest() for p in protocols]
            read = next(
                (
                    r
                    for r in self.options.socket_reads
                    if r.url == url and r.protocol_sha256 == protocol_hashes
                ),
                None,
            )
            if not self.t.in_scope(http) or not await self.t.public_address(http):
                reason = "socket_scope_or_address"
            elif protocols and read is None:
                reason = "socket_subprotocol_not_declared"
            elif self.connection_budget():
                reason = "socket_connection_budget"
            elif self.t.requests >= self.t.policy.max_requests:
                reason = "request_budget"
            else:
                reason = self.gate(http)
            if not reason and not await self.robots(http):
                reason = "robots_disallow_or_unavailable"
            if not reason and self.t.requests >= self.t.policy.max_requests:
                reason = "request_budget"
            if not reason:
                reason = self.gate(http)
            # Robots/address checks may yield while another route reserves its
            # slot. Recheck immediately before the synchronous reservation.
            if not reason and self.connection_budget():
                reason = "socket_connection_budget"
            if reason:
                self.notify(reason, url)
                await ws.close(code=1008, reason=reason[:100])
                return
            self.t.requests += 1
            self.connections += 1
            key = uuid4().hex
            row = {"ws": ws, "upstream": None, "url": url, "http": http, "sends": 0}
            self.active[key] = row
            if not self.record(
                kind="open",
                connection=key,
                protocol="websocket",
                url=url,
                protocols_sha256=hashlib.sha256(repr(protocols).encode()).hexdigest(),
            ):
                await self.finish(key, "event_capture_budget")
                return

            def outgoing(message):
                if key not in self.active or row.get("closing"):
                    return
                data = message.encode() if isinstance(message, str) else message
                hashed = hashlib.sha256(data).hexdigest()
                reason = self.gate(http)
                if not reason and (
                    read is None
                    or hashed not in read.message_sha256
                    or row["sends"] >= read.max_sends
                    or read.message_encoding != ("utf8" if isinstance(message, str) else "binary")
                ):
                    reason = "socket_message_not_declared_read"
                if not reason and len(data) > self.options.max_message_bytes:
                    reason = "socket_message_byte_budget"
                if reason:
                    self.notify(reason, url)
                    self.halt(key, reason)
                    return
                row["sends"] += 1
                if self.record(kind="sent", connection=key, url=url, bytes=len(data), sha256=hashed):
                    try:
                        row["upstream"].send(message)
                    except Exception:
                        self.notify("socket_forward_failed", url)
                        self.halt(key, "socket_forward_failed")
                else:
                    self.halt(key, "event_capture_budget")

            ws.on_message(outgoing)  # Disable automatic forwarding before upstream connection.
            upstream = ws.connect_to_server()
            row["upstream"] = upstream

            def incoming(message):
                if key not in self.active or row.get("closing"):
                    return
                data = message.encode() if isinstance(message, str) else message
                reason = self.gate(http)
                if not reason and (
                    self.messages >= self.options.max_messages
                    or len(data) > self.options.max_message_bytes
                    or self.received + len(data) > self.options.max_total_bytes
                    or self.t.bytes + len(data) > self.t.policy.max_total_bytes
                ):
                    reason = "event_capture_budget"
                if reason:
                    self.notify(reason, url)
                    self.halt(key, reason)
                    return
                self.messages += 1
                self.received += len(data)
                self.t.bytes += len(data)
                if self.record(
                    kind="message", connection=key, url=url, protocol="websocket", payload=message
                ):
                    try:
                        ws.send(message)
                    except Exception:
                        self.notify("socket_forward_failed", url)
                        self.halt(key, "socket_forward_failed")
                else:
                    self.halt(key, "event_capture_budget")

            upstream.on_message(incoming)
            # Keep default close forwarding. Playwright 1.61's Python on_close adapter
            # indexes optional code/reason fields and can throw before our callback.
            # Reserve this connection until the window ends; do not invent peer EOF.
        except Exception:
            self.notify("socket_admission_failed", url)
            await ws.close(code=1008, reason="Socket admission failed")

    async def finish(self, key, reason, code=None):
        row = self.active.pop(key, None)
        if row is None:
            return
        self.record(kind="end", connection=key, url=row["url"], reason=reason, code=code)
        for socket in (row["upstream"], row["ws"]):
            if socket:
                try:
                    await socket.close(
                        code=1000 if reason in {"peer_closed", "page_closed", "window_ended"} else 1008,
                        reason="",
                    )
                except Exception:
                    pass

    async def close(self, *_):
        self.closed = True
        for key in list(self.active):
            await self.finish(key, "window_ended")
        if self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)


async def install(context, transport):
    from .worker_policy import install as install_workers

    workers = await install_workers(context, context.browser)
    gate = SocketPolicy(context, transport)
    workers.notice = lambda url: gate.notify("worker_network_not_governed", url)
    await context.route_web_socket("**/*", gate.route)
    context.on("close", gate.close)
    context._magic_sockets = gate
    return gate
