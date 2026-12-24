"""Observe admitted fetch/XHR SSE bodies before response headers are released."""

import asyncio
import base64
import hashlib
import time
from uuid import uuid4

from .event_store import EventLimit
from .urls import safe_url


def sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


class FetchStreams:
    def __init__(self, events):
        self.events, self.b, self.e = events, events.b, events.e
        self.store, self.options = events.store.streams, events.options.fetch_streams
        self.requests, self.sessions, self.rows = {}, {}, {}
        self.observed, self.targets, self.ready = {}, {}, {}
        self.native, self.context_id = None, None
        self.observation_changed = asyncio.Event()
        self.total, self.active = 0, set()
        self.pending_bytes = self.pending_count = 0
        self.started, self.closed = time.monotonic(), False

    async def start(self):
        from .stream_cdp import StreamCDP

        session = await self.b.context.new_cdp_session(self.b.page)
        try:
            self.context_id = (await session.send("Target.getTargetInfo"))["targetInfo"]["browserContextId"]
        finally:
            await session.detach()
        self.native = await StreamCDP(
            self.e.runtime.stream_endpoint,
            self.options,
            self.native_event,
            lambda reason: self.fail(reason, self.e.request.url),
        ).start()
        await self.native.send(
            "Target.setAutoAttach",
            {
                "autoAttach": True,
                "waitForDebuggerOnStart": True,
                "flatten": True,
                "filter": [{"type": "page"}, {"type": "iframe"}, {"exclude": True}],
            },
        )
        if self.ready:
            await asyncio.gather(*self.ready.values())

    def native_event(self, message):
        if self.closed:
            return
        method, event, token = message.get("method"), message.get("params", {}), message.get("sessionId")
        if method == "Target.attachedToTarget":
            target = event["targetInfo"]
            if target.get("browserContextId") != self.context_id or target["type"] not in {"page", "iframe"}:
                self.fail("stream_unexpected_target", self.e.request.url)
                return
            if len(self.targets) >= self.e.request.max_targets:
                self.fail("stream_target_budget", self.e.request.url)
                return
            child = event["sessionId"]
            if child in self.targets:
                return
            self.targets[child] = target
            task = asyncio.create_task(self.prepare(child, event.get("waitingForDebugger", False)))
            self.ready[child] = task
            task.add_done_callback(self.prepared)
        elif method == "Target.detachedFromTarget":
            for (owner, _), row in self.rows.items():
                if owner == event.get("sessionId") and not row["ended"]:
                    self.finish(row, "target_detached")
        elif token in self.targets:
            if method == "Network.requestWillBeSent" and event.get("type") in {"Fetch", "XHR"}:
                if len(self.observed) >= self.e.request.max_requests:
                    self.fail("stream_request_evidence_budget", event["request"]["url"])
                    return
                self.observed[token, event["requestId"]] = {
                    "frame_id": event.get("frameId", ""),
                    "url": event["request"]["url"],
                    "method": event["request"]["method"],
                }
                self.observation_changed.set()
            elif method == "Network.dataReceived":
                self.data(token, event)
            elif method in {"Network.loadingFinished", "Network.loadingFailed"}:
                self.end(token, event, "response_ended" if method.endswith("Finished") else "response_failed")

    async def prepare(self, token, waiting):
        await self.native.send("Network.enable", session=token)
        await self.native.send(
            "Target.setAutoAttach",
            {
                "autoAttach": True,
                "waitForDebuggerOnStart": True,
                "flatten": True,
                "filter": [{"type": "iframe"}, {"exclude": True}],
            },
            token,
        )
        if waiting:
            await self.native.send("Runtime.runIfWaitingForDebugger", session=token)

    def prepared(self, task):
        if not task.cancelled() and task.exception() is not None and not self.closed:
            self.fail("stream_network_enable_failed", self.e.request.url)

    async def request(self, event):
        if self.closed or event.get("resourceType") not in {"XHR", "Fetch"} or not event.get("networkId"):
            return
        if len(self.requests) >= self.e.request.max_requests:
            self.fail("stream_request_evidence_budget", event["request"]["url"])
            return
        self.requests[event["requestId"]] = {
            "request": event["request"],
            "network_id": event["networkId"],
            "frame_id": event.get("frameId", ""),
            "context": dict(self.b.active),
        }

    def fail(self, reason, url, *, halt=True):
        self.events.notice(reason, url)
        if halt:
            self.e.limit_reason = reason
            if self.events.close_task is None:
                self.events.close_task = asyncio.create_task(self.b.context.close())

    def gate(self, row):
        t = self.e.discovery.transport
        if self.closed or t.closed:
            return "stream_context_closed"
        if t.profile and t.profile.data["expires_at"] <= time.time():
            return "access:profile_expired"
        reason = t.access_gate(row["url"], row["method"], row["body"])
        if reason:
            return "access:" + reason
        if time.monotonic() - self.started >= self.e.request.max_seconds:
            return "stream_time_budget"
        return ""

    async def locate(self, proof):
        # The Fetch gate and flat observer use different transports. Wait for
        # the exact request evidence, never infer an owner from arrival order.
        while not self.closed:
            self.observation_changed.clear()
            matches = [
                token
                for (token, request), row in self.observed.items()
                if request == proof["network_id"]
                and row["frame_id"] == proof["frame_id"]
                and row["url"] == proof["request"]["url"]
                and row["method"] == proof["request"]["method"]
            ]
            if len(matches) == 1:
                return matches[0]
            if matches:
                raise ValueError("Stream request target is ambiguous")
            await self.observation_changed.wait()
        raise ValueError("Stream observer closed before request ownership")

    async def response(self, event):
        if self.closed or event.get("resourceType") not in {"XHR", "Fetch"}:
            return
        headers = {}
        for item in event.get("responseHeaders", []):
            key = item["name"].lower()
            if key not in {"content-type", "content-encoding", "content-length", "content-range"}:
                continue
            if key in headers or len(item["value"].encode()) > 2000:
                self.fail("stream_response_headers_unusable", event["request"]["url"], halt=False)
                return
            headers[key] = item["value"]
        mime = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        line_options = self.options.json_lines
        line_format = line_options.mime_types.get(mime) if line_options is not None else None
        if mime != "text/event-stream" and line_format is None:
            return
        url = event["request"]["url"]
        proof = self.requests.get(event["requestId"])
        if (
            proof is None
            or proof["network_id"] != event.get("networkId")
            or proof["frame_id"] != event.get("frameId")
            or proof["request"]["url"] != url
            or proof["request"]["method"] != event["request"]["method"]
        ):
            self.fail("stream_request_identity_unavailable", url, halt=False)
            return
        if not 200 <= event.get("responseStatusCode", 0) < 300:
            self.fail("stream_response_not_successful", url, halt=False)
            return
        row = dict(
            url=url,
            frame_id=proof["frame_id"],
            method=proof["request"]["method"],
            body=proof["request"].get("postData"),
            connection=uuid4().hex,
            opening=True,
            pending=[],
            pending_end=None,
            ended=False,
        )
        try:
            async with asyncio.timeout(self.options.max_observer_seconds):
                token = await self.locate(proof)
                target = self.targets[token]
                if reason := self.gate(row):
                    raise EventLimit(reason)
                if reason := self.events.connection_budget():
                    raise EventLimit(reason)
                # No await between the shared budget check and reservation.
                self.total += 1
                self.active.add(row["connection"])
                self.rows[token, proof["network_id"]] = row
                self.store.open(
                    dict(
                        connection=row["connection"],
                        url=safe_url(url),
                        url_sha256=sha(url),
                        method=row["method"],
                        request_body_sha256=sha(row["body"]) if row["body"] is not None else None,
                        fetch_request_id=event["requestId"],
                        network_request_id=proof["network_id"],
                        frame_id=proof["frame_id"],
                        target_id=target["targetId"],
                        target_association="cdp_frame_and_target_id",
                        admission="guarded_context_response",
                        status=event["responseStatusCode"],
                        response_headers=headers,
                        representation="content_decoded_response_bytes",
                        **({"line_framing": line_options.framing(line_format)} if line_format else {}),
                        **proof["context"],
                    )
                )
                result = await self.native.send(
                    "Network.streamResourceContent", {"requestId": proof["network_id"]}, token
                )
                self.accept(row, self.decode(result["bufferedData"]))
                while row["pending"]:
                    data = row["pending"].pop(0)
                    self.pending_bytes -= len(data)
                    self.pending_count -= 1
                    self.accept(row, data)
                row["opening"] = False
                if row["pending_end"]:
                    self.finish(row, row["pending_end"])
        except EventLimit as exc:
            self.fail(str(exc), url)
            self.finish_if_open(row, "capture_limit")
        except Exception:
            self.fail("fetch_stream_observer_unavailable", url, halt=False)
            self.finish_if_open(row, "observer_unavailable")

    def decode(self, encoded):
        if len(encoded) > ((self.options.max_pending_bytes + 2) // 3) * 4:
            raise EventLimit("stream_pending_byte_budget")
        data = base64.b64decode(encoded, validate=True)
        if len(data) > self.options.max_pending_bytes:
            raise EventLimit("stream_pending_byte_budget")
        return data

    def accept(self, row, data):
        if row["ended"]:
            return
        t = self.e.discovery.transport
        if reason := self.gate(row):
            raise EventLimit(reason)
        for at in range(0, len(data), self.options.max_chunk_bytes):
            block = data[at : at + self.options.max_chunk_bytes]
            if t.bytes + len(block) > self.e.request.max_total_bytes:
                raise EventLimit("captured_byte_budget")
            failure = self.store.feed(row["connection"], block)
            t.bytes += len(block)
            if failure:
                raise EventLimit(failure)

    def data(self, token, event):
        row = self.rows.get((token, event["requestId"]))
        if self.closed or row is None or row["ended"]:
            return
        try:
            if "data" not in event:
                if not row["opening"] and event.get("dataLength", 0):
                    raise EventLimit("stream_data_not_observed")
                return
            data = self.decode(event["data"])
            if row["opening"]:
                if (
                    self.pending_bytes + len(data) > self.options.max_pending_bytes
                    or self.pending_count >= self.options.max_pending_events
                ):
                    raise EventLimit("stream_pending_byte_budget")
                row["pending"].append(data)
                self.pending_bytes += len(data)
                self.pending_count += 1
            else:
                self.accept(row, data)
        except (ValueError, TypeError) as exc:
            self.fail(str(exc) if isinstance(exc, EventLimit) else "stream_capture_failed", row["url"])
            self.finish_if_open(row, "capture_limit")

    def response_seen(self, token, event):
        return (token, event["requestId"]) in self.rows or any(
            key[1] == event["requestId"]
            and row["frame_id"] == event.get("frameId")
            and row["url"] == event["response"]["url"]
            for key, row in self.rows.items()
        )

    def end(self, token, event, reason):
        row = self.rows.get((token, event["requestId"]))
        if self.closed or row is None or row["ended"]:
            return
        if row["opening"]:
            row["pending_end"] = reason
        else:
            self.finish(row, reason)

    def finish_if_open(self, row, reason):
        if row["connection"] in self.store.opened:
            self.finish(row, reason)
        else:
            row["ended"] = True
            self.active.discard(row["connection"])

    def finish(self, row, reason):
        if row["ended"]:
            return
        if row["opening"] and reason == "window_ended":
            self.events.notice("stream_opening_interrupted", row["url"])
        source = self.store.opened[row["connection"]]
        headers = source.get("response_headers", {})
        length = headers.get("content-length", "")
        if (
            reason == "response_ended"
            and row["method"] != "HEAD"
            and headers.get("content-encoding", "").strip().lower() in {"", "identity"}
            and length.isascii()
            and length.isdigit()
            and int(length) != self.store.parsers[row["connection"]].received
        ):
            self.events.notice("stream_response_length_mismatch", row["url"])
            if "line_framing" in source:
                reason = "response_length_mismatch"
        row["ended"] = True
        self.active.discard(row["connection"])
        for data in row["pending"]:
            self.pending_bytes -= len(data)
            self.pending_count -= 1
        row["pending"].clear()
        try:
            if failure := self.store.end(row["connection"], reason):
                self.events.notice(failure, row["url"])
        except (ValueError, TypeError) as exc:
            self.fail(str(exc) if isinstance(exc, EventLimit) else "stream_end_capture_failed", row["url"])
        if reason in {"response_failed", "observer_unavailable", "capture_limit", "target_detached"}:
            self.events.notice("stream_" + reason, row["url"])

    async def close(self):
        self.closed = True
        self.observation_changed.set()
        for row in self.rows.values():
            self.finish_if_open(row, "window_ended")
        for task in self.ready.values():
            if not task.done():
                task.cancel()
        if self.ready:
            await asyncio.gather(*self.ready.values(), return_exceptions=True)
        if self.native is not None:
            await self.native.close()
