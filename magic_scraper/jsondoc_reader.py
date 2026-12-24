"""Bounded byte framing, explicit array selection and whole-document validation."""

import hashlib
from .jsonl_reader import parse
from .jsondoc_spec import JSONDocumentProblem as Problem

CHUNK = 65536
WS = b" \t\r\n"
END = WS + b",]}"


class Input:
    def __init__(self, stream, tick):
        self.stream, self.tick = stream, tick
        self.buffer = b""
        self.at = self.offset = self.bytes = 0
        self.eof = False
        self.hashed = hashlib.sha256()

    def peek(self):
        if self.at == len(self.buffer) and not self.eof:
            self.tick()
            self.buffer = self.stream.read(CHUNK)
            self.at = 0
            self.bytes += len(self.buffer)
            self.hashed.update(self.buffer)
            self.eof = not self.buffer
        return self.buffer[self.at] if self.at < len(self.buffer) else None

    def take(self):
        value = self.peek()
        if value is None:
            raise Problem("json_unexpected_eof")
        self.at += 1
        self.offset += 1
        return value

    def skip(self):
        while self.peek() is not None and self.peek() in WS:
            self.take()


def item_value(raw, key, ordinal, start, pointer, req, tick=lambda: None):
    if len(raw) > req.max_item_bytes:
        raise Problem("json_item_byte_budget")
    record, numbers = parse(raw, req, tick)
    return dict(
        _source=dict(
            file=key,
            item=ordinal,
            pointer=pointer,
            byte_start=start,
            byte_end=start + len(raw),
            item_sha256=hashlib.sha256(raw).hexdigest(),
            kind="json",
        ),
        raw_json=raw.decode("utf-8"),
        record=record,
        number_tokens=numbers,
    )


class Reader:
    def __init__(self, stream, key, req, tick=lambda: None):
        self.input = Input(stream, tick)
        self.key, self.req, self.tick = key, req, tick
        self.ordinal = self.tokens = self.scope_keys = self.scope_bytes = 0
        self.selected = False
        self.receipt = None

    def token(self):
        self.tokens += 1
        if self.tokens > self.req.max_scan_tokens:
            raise Problem("json_scan_token_budget")

    def frame(self, depth=0):
        inp, req = self.input, self.req
        start, first = inp.offset, inp.peek()
        if first is None or first in b",]}":
            raise Problem("json_missing_value")
        raw, stack = bytearray(), []
        composite, string = first in b"[{", first == 34
        quoted = escaped = False
        token_bytes = 0
        atom = False
        while True:
            b = inp.peek()
            if b is None:
                if composite or string:
                    raise Problem("json_unfinished_value")
                break
            if not composite and not string and b in END:
                break
            if len(raw) >= req.max_item_bytes:
                raise Problem("json_item_byte_budget")
            b = inp.take()
            raw.append(b)
            if quoted:
                token_bytes += 1
                if token_bytes > req.max_token_bytes:
                    raise Problem("json_token_byte_budget")
                if escaped:
                    escaped = False
                elif b == 92:
                    escaped = True
                elif b == 34:
                    quoted = False
                    if string:
                        break
            elif b == 34:
                self.token()
                quoted, token_bytes, atom = True, 1, False
            elif b in b"{}[],:" or b in WS:
                atom = False
                if b not in WS:
                    self.token()
                if b in b"[{":
                    stack.append(93 if b == 91 else 125)
                    if depth + len(stack) > req.max_depth:
                        raise Problem("json_depth_budget")
                elif b in b"]}":
                    if not stack or stack.pop() != b:
                        raise Problem("json_mismatched_container")
                    if not stack:
                        break
            else:
                if not atom:
                    self.token()
                    token_bytes, atom = 0, True
                token_bytes += 1
                if token_bytes > req.max_token_bytes:
                    raise Problem("json_token_byte_budget")
        return start, bytes(raw)

    def punct(self, expected):
        if self.input.take() != expected:
            raise Problem("json_invalid_separator")
        self.token()

    def array(self, pointer, depth, selected=False):
        self.punct(91)
        self.input.skip()
        if self.input.peek() == 93:
            self.punct(93)
            return
        index = 0
        while True:
            path = pointer + "/" + str(index)
            if selected:
                start, raw = self.frame(depth)
                self.ordinal += 1
                yield item_value(raw, self.key, self.ordinal, start, path, self.req, self.tick)
            else:
                yield from self.walk(path, depth)
            self.input.skip()
            if self.input.peek() == 93:
                self.punct(93)
                return
            self.punct(44)
            self.input.skip()
            if self.input.peek() == 93:
                raise Problem("json_trailing_comma")
            index += 1

    def walk(self, pointer, depth):
        self.tick()
        inp, req = self.input, self.req
        first = inp.peek()
        if pointer == req.array_pointer:
            if self.selected or first != 91:
                raise Problem("json_selected_value_not_array")
            if depth + 1 > req.max_depth:
                raise Problem("json_depth_budget")
            self.selected = True
            yield from self.array(pointer, depth + 1, True)
        elif first == 91:
            if depth + 1 > req.max_depth:
                raise Problem("json_depth_budget")
            yield from self.array(pointer, depth + 1)
        elif first == 123:
            if depth + 1 > req.max_depth:
                raise Problem("json_depth_budget")
            self.punct(123)
            inp.skip()
            keys, key_bytes = set(), 0
            try:
                if inp.peek() == 125:
                    self.punct(125)
                    return
                while True:
                    if inp.peek() != 34:
                        raise Problem("json_expected_object_key")
                    _, raw = self.frame(depth + 1)
                    name, _ = parse(raw, req, self.tick)
                    if name in keys:
                        raise Problem("duplicate_json_key")
                    size = len(raw)
                    if (
                        self.scope_keys + 1 > req.max_scope_keys
                        or self.scope_bytes + size > req.max_scope_key_bytes
                    ):
                        raise Problem("json_scope_key_budget")
                    keys.add(name)
                    key_bytes += size
                    self.scope_keys += 1
                    self.scope_bytes += size
                    inp.skip()
                    self.punct(58)
                    inp.skip()
                    path = pointer + "/" + name.replace("~", "~0").replace("/", "~1")
                    yield from self.walk(path, depth + 1)
                    inp.skip()
                    if inp.peek() == 125:
                        self.punct(125)
                        return
                    self.punct(44)
                    inp.skip()
            finally:
                self.scope_keys -= len(keys)
                self.scope_bytes -= key_bytes
        else:
            _, raw = self.frame(depth)
            parse(raw, req, self.tick)

    def __iter__(self):
        inp, req = self.input, self.req
        if inp.peek() == 239:
            if bytes(inp.take() for _ in range(3)) != b"\xef\xbb\xbf" or req.bom != "allow":
                raise Problem("json_bom_rejected")
        inp.skip()
        if req.mode == "document":
            start, raw = self.frame()
            self.ordinal = 1
            yield item_value(raw, self.key, 1, start, "", req, self.tick)
        else:
            yield from self.walk("", 0)
            if not self.selected:
                raise Problem("json_array_pointer_not_found")
        inp.skip()
        if inp.peek() is not None:
            raise Problem("json_trailing_data")
        self.receipt = dict(
            bytes=inp.offset,
            sha256=inp.hashed.hexdigest(),
            items=self.ordinal,
            tokens=self.tokens,
            mode=req.mode,
            array_pointer=req.array_pointer,
            bom=req.bom,
        )


def items(path, key, req, tick):
    with path.open("rb") as stream:
        reader = Reader(stream, key, req, tick)
        yield from reader
