"""Bounded WHATWG event-stream framing over content-decoded response bytes."""

import codecs
import hashlib
import json
from copy import copy


class SSELimit(ValueError):
    pass


class SSEParser:
    def __init__(self, *, max_line_bytes=65536, max_event_bytes=2_000_000):
        self.decoder = codecs.getincrementaldecoder("utf-8-sig")("replace")
        self.max_line_bytes, self.max_event_bytes = max_line_bytes, max_event_bytes
        self.line, self.data = [], []
        self.line_bytes = self.data_bytes = 0
        self.skip_lf = False
        self.event = self.last_id = ""
        self.retry = None
        self.closed = self.busy = self.failed = False
        self.received = self.emitted = 0
        self.raw_hash = hashlib.sha256()

    def finish_line(self):
        line = "".join(self.line)
        self.line, self.line_bytes = [], 0
        if not line:
            event = (
                {"data": "\n".join(self.data), "event": self.event or "message", "id": self.last_id}
                if self.data
                else None
            )
            self.data, self.data_bytes, self.event = [], 0, ""
            return event
        if line.startswith(":"):
            return None
        field, colon, value = line.partition(":")
        if colon and value.startswith(" "):
            value = value[1:]
        if field == "data":
            size = len(value.encode()) + 1
            if self.data_bytes + size > self.max_event_bytes:
                raise SSELimit("stream_event_byte_budget")
            self.data.append(value)
            self.data_bytes += size
        elif field == "event":
            self.event = value
        elif field == "id" and "\0" not in value:
            self.last_id = value
        elif field == "retry" and value and value.isascii() and value.isdigit():
            # Retry is evidence, not permission to open another request. Retain
            # digits verbatim; arbitrarily long integers need no conversion.
            self.retry = value
        return None

    def feed(self, data):
        if self.closed or self.busy or self.failed:
            raise ValueError("Stream parser is not at an open chunk boundary")
        self.busy = True
        try:
            self.raw_hash.update(data)
            self.received += len(data)
            for char in self.decoder.decode(data, final=False):
                if self.skip_lf:
                    self.skip_lf = False
                    if char == "\n":
                        continue
                if char in "\r\n":
                    self.skip_lf = char == "\r"
                    event = self.finish_line()
                    if event is not None:
                        self.emitted += 1
                        yield event
                else:
                    size = len(char.encode())
                    if self.line_bytes + size > self.max_line_bytes:
                        raise SSELimit("stream_line_byte_budget")
                    self.line.append(char)
                    self.line_bytes += size
        except BaseException:
            self.failed = True
            raise
        finally:
            self.busy = False

    def checkpoint(self):
        if self.busy or self.failed:
            raise ValueError("Stream parser is not at a complete chunk boundary")
        carry, flag = self.decoder.getstate()
        state = dict(
            codec=1,
            max_line_bytes=self.max_line_bytes,
            max_event_bytes=self.max_event_bytes,
            utf8_carry=carry.hex(),
            utf8_state=flag,
            line="".join(self.line),
            line_bytes=self.line_bytes,
            skip_lf=self.skip_lf,
            data=self.data,
            data_bytes=self.data_bytes,
            event=self.event,
            last_id=self.last_id,
            retry=self.retry,
            closed=self.closed,
        )
        encoded = json.dumps(state, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()
        return dict(
            received=self.received,
            raw_sha256=self.raw_hash.hexdigest(),
            emitted=self.emitted,
            state_sha256=hashlib.sha256(encoded).hexdigest(),
        )

    def copy(self):
        if self.busy:
            raise ValueError("Stream parser is inside a chunk")
        result = copy(self)
        result.decoder = codecs.getincrementaldecoder("utf-8-sig")("replace")
        result.decoder.setstate(self.decoder.getstate())
        result.raw_hash = self.raw_hash.copy()
        result.line, result.data = list(self.line), list(self.data)
        return result

    def finish(self):
        if self.closed or self.busy or self.failed:
            raise ValueError("Stream parser cannot finish from its current state")
        carry = self.decoder.getstate()[0]
        self.decoder.decode(b"", final=True)
        unfinished = bool(self.line or self.data or carry)
        # EOF never dispatches an incomplete event, including a trailing data
        # line. The raw journal still contains every accepted response byte.
        self.line, self.line_bytes, self.data, self.data_bytes = [], 0, [], 0
        self.closed = True
        return {"unfinished_event": unfinished}
