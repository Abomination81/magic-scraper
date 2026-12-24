"""Bounded flat CDP transport to this run's isolated loopback browser."""

import asyncio
import json
from urllib.parse import urlsplit


class StreamCDP:
    def __init__(self, endpoint, options, receive, failure):
        parsed = urlsplit(endpoint)
        if parsed.scheme != "ws" or parsed.hostname != "127.0.0.1" or not parsed.port:
            raise ValueError("Stream observer requires an isolated loopback browser endpoint")
        self.endpoint, self.options = endpoint, options
        self.receive, self.failure = receive, failure
        self.ws, self.reader = None, None
        self.pending, self.sequence, self.closed = {}, 0, False

    async def start(self):
        from websockets.asyncio.client import connect

        self.ws = await connect(
            self.endpoint,
            proxy=None,
            open_timeout=self.options.max_observer_seconds,
            close_timeout=1,
            max_size=self.options.max_pending_bytes * 2 + 65536,
            max_queue=self.options.max_pending_events,
        )
        self.reader = asyncio.create_task(self.read())
        return self

    async def send(self, method, params=None, session=None):
        if self.closed or len(self.pending) >= self.options.max_pending_events:
            raise ValueError("Stream command capacity unavailable")
        self.sequence += 1
        n = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.pending[n] = future
        value = dict(id=n, method=method, params=params or {})
        if session is not None:
            value["sessionId"] = session
        try:
            async with asyncio.timeout(self.options.max_observer_seconds):
                await self.ws.send(json.dumps(value))
                return await future
        finally:
            self.pending.pop(n, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()

    async def read(self):
        try:
            async for raw in self.ws:
                message = json.loads(raw)
                if "id" in message:
                    future = self.pending.get(message["id"])
                    if future is not None and not future.done():
                        if "error" in message:
                            future.set_exception(ValueError("Stream native command rejected"))
                        else:
                            future.set_result(message.get("result", {}))
                else:
                    self.receive(message)
        except asyncio.CancelledError:
            raise
        except Exception:
            if not self.closed:
                self.failure("stream_native_connection_failed")
        finally:
            if not self.closed:
                self.failure("stream_native_connection_ended")
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(ValueError("Stream observer disconnected"))

    async def close(self):
        self.closed = True
        if self.ws is not None:
            await self.ws.close()
        if self.reader:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
