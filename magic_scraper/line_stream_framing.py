"""Bounded UTF-8 physical lines with exact raw positions and explicit EOF semantics."""

from copy import copy
import hashlib

from .jsonl_reader import line_value
from .jsonl_spec import JSONLinesProblem
from .line_stream_spec import LineFraming, line_request
from .recipes import canonical


class LineParser:
    def __init__(self, framing):
        self.framing = LineFraming.model_validate(framing).model_dump()
        self.request = line_request(self.framing)
        self.tail = bytearray()
        self.offset = self.lines = self.received = 0
        self.raw_hash = hashlib.sha256()
        self.busy = self.failed = self.closed = False
        self.failure = ""
        self.end_reason = None

    def emit(self, raw):
        if self.framing["format"] == "ndjson":
            text = raw[:-1] if raw.endswith(b"\n") else raw
            if text.endswith(b"\r"):
                text = text[:-1]
            if b"\r" in text or b"\n" in text:
                raise JSONLinesProblem("ndjson_embedded_delimiter")
        row = line_value(raw, "stream", self.lines + 1, self.offset, self.request)
        payload = row["raw_line"]
        if self.lines == 0 and self.request.bom == "allow" and payload.startswith("\ufeff"):
            payload = payload[1:]
        self.lines += 1
        self.offset += len(raw)
        return {"payload": payload, "json_line": row["_source"]}

    def feed(self, data):
        if self.busy or self.closed or self.failed:
            raise ValueError("Line parser is not at an open chunk boundary")
        self.busy = True
        try:
            self.raw_hash.update(data)
            self.received += len(data)
            start = 0
            while start < len(data):
                newline = data.find(b"\n", start)
                end = newline + 1 if newline >= 0 else len(data)
                if len(self.tail) + end - start > self.request.max_line_bytes:
                    raise JSONLinesProblem("json_line_byte_budget")
                self.tail.extend(data[start:end])
                start = end
                if newline >= 0:
                    message = self.emit(bytes(self.tail))
                    self.tail.clear()
                    yield message
        except BaseException as exc:
            self.failed = True
            self.failure = str(exc) if isinstance(exc, JSONLinesProblem) else "line_chunk_abandoned"
            raise
        finally:
            self.busy = False

    def copy(self):
        if self.busy:
            raise ValueError("Line parser is inside a chunk")
        child = copy(self)
        child.tail = self.tail.copy()
        child.raw_hash = self.raw_hash.copy()
        child.framing = dict(self.framing)
        child.request = self.request.model_copy(deep=True)
        return child

    def checkpoint(self):
        if self.busy or self.failed:
            raise ValueError("Line parser is not at a complete chunk boundary")
        state = dict(
            codec=2,
            framing=self.framing,
            tail=self.tail.hex(),
            offset=self.offset,
            lines=self.lines,
            closed=self.closed,
            end_reason=self.end_reason,
        )
        return dict(
            received=self.received,
            raw_sha256=self.raw_hash.hexdigest(),
            emitted=self.lines,
            state_sha256=hashlib.sha256(canonical(state).encode()).hexdigest(),
        )

    def finish(self, reason):
        if self.busy or self.closed or self.failed:
            raise ValueError("Line parser cannot finish from its current state")
        messages = []
        try:
            if reason == "response_ended" and self.tail:
                if self.framing["format"] == "ndjson":
                    raise JSONLinesProblem("ndjson_final_delimiter_missing")
                messages.append(self.emit(bytes(self.tail)))
                self.tail.clear()
            self.closed = True
            self.end_reason = reason
            return messages
        except JSONLinesProblem as exc:
            self.failed, self.failure = True, str(exc)
            raise
