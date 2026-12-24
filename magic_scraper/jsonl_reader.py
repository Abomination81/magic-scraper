"""Bound each physical line before strict parsing; retain original bytes and numbers."""

import hashlib
import json
from .jsonl_spec import JSONLinesProblem


class Number(str):
    pass


def preflight(raw, req, tick):
    depth = tokens = i = 0
    length = len(raw)
    punctuation = b"{}[],:"
    separators = punctuation + b" \t\r\n"
    while i < length:
        if i % 65536 == 0:
            tick()
        c = raw[i]
        if c in b" \t\r\n":
            i += 1
            continue
        tokens += 1
        if tokens > req.max_tokens:
            raise JSONLinesProblem("json_token_count_budget")
        start = i
        if c == 34:
            i += 1
            escaped = False
            while i < length:
                c = raw[i]
                i += 1
                if i - start > req.max_token_bytes:
                    raise JSONLinesProblem("json_token_byte_budget")
                if i % 65536 == 0:
                    tick()
                if escaped:
                    escaped = False
                elif c == 92:
                    escaped = True
                elif c == 34:
                    break
            else:
                raise JSONLinesProblem("malformed_json_line")
        elif c in punctuation:
            if c in b"{[":
                depth += 1
                if depth > req.max_depth:
                    raise JSONLinesProblem("json_depth_budget")
            elif c in b"}]":
                depth -= 1
                if depth < 0:
                    raise JSONLinesProblem("malformed_json_line")
            i += 1
        else:
            while i < length and raw[i] not in separators:
                i += 1
                if i - start > req.max_token_bytes:
                    raise JSONLinesProblem("json_token_byte_budget")
                if i % 65536 == 0:
                    tick()


def parse(raw, req, tick):
    preflight(raw, req, tick)

    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise JSONLinesProblem("duplicate_json_key")
            value[key] = item
        return value

    def constant(_):
        raise JSONLinesProblem("nonfinite_json_literal")

    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=pairs,
            parse_int=Number,
            parse_float=Number,
            parse_constant=constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise JSONLinesProblem("malformed_json_line") from None
    numbers = []

    def convert(item, path):
        if isinstance(item, Number):
            # JSON has arbitrary precision. Never send its decimal/exponent through float().
            native = not any(c in item for c in ".eE") and item != "-0" and len(item) <= 17
            integer = int(item) if native else None
            native = native and abs(integer) <= 2**53 - 1
            numbers.append(
                {"pointer": path, "lexeme": str(item), "encoding": "integer" if native else "tagged"}
            )
            return integer if native else {"$number": str(item)}
        if isinstance(item, dict):
            result = {
                convert(k, path): convert(v, path + "/" + k.replace("~", "~0").replace("/", "~1"))
                for k, v in item.items()
            }
            # Escape real objects using reserved representation keys, so a literal
            # {"$number":"1.2"} cannot compare equal to the JSON number 1.2.
            return (
                {"$object": [[k, v] for k, v in sorted(result.items())]}
                if any(k in result for k in ("$number", "$object"))
                else result
            )
        if isinstance(item, list):
            return [convert(v, path + "/" + str(i)) for i, v in enumerate(item)]
        if isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                raise JSONLinesProblem("unpaired_unicode_surrogate") from None
        return item

    return convert(value, ""), numbers


def original_value(value):
    """Recover container shape for path/URL discovery; numbers keep their lexical text."""
    if isinstance(value, dict):
        if set(value) == {"$number"}:
            return Number(value["$number"])
        if set(value) == {"$object"}:
            return {k: original_value(v) for k, v in value["$object"]}
        return {k: original_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [original_value(v) for v in value]
    return value


def url_values(value, path=""):
    """Visit original JSON values, excluding representation markers and original object keys."""
    stack = [(value, path)]
    while stack:
        item, pointer = stack.pop()
        if isinstance(item, str) and item.startswith(("http://", "https://")):
            yield item, pointer
        elif isinstance(item, dict):
            if set(item) == {"$number"}:
                continue
            pairs = item["$object"] if set(item) == {"$object"} else item.items()
            for key, child in reversed(list(pairs)):
                stack.append((child, pointer + "/" + key.replace("~", "~0").replace("/", "~1")))
        elif isinstance(item, list):
            for index in range(len(item) - 1, -1, -1):
                stack.append((item[index], pointer + "/" + str(index)))


def line_value(raw, key, ordinal, start, req, tick=lambda: None):
    if len(raw) > req.max_line_bytes:
        raise JSONLinesProblem("json_line_byte_budget")
    try:
        original = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise JSONLinesProblem("invalid_utf8_line") from None
    data = raw
    if ordinal == 1 and data.startswith(b"\xef\xbb\xbf"):
        if req.bom != "allow":
            raise JSONLinesProblem("jsonl_bom_rejected")
        data = data[3:]
    blank = not data.strip(b" \t\r\n")
    if blank and req.blank_lines == "reject":
        raise JSONLinesProblem("blank_json_line")
    value, numbers = (None, []) if blank else parse(data, req, tick)
    return {
        "_source": {
            "file": key,
            "line": ordinal,
            "byte_start": start,
            "byte_end": start + len(raw),
            "line_sha256": hashlib.sha256(raw).hexdigest(),
            "kind": "blank" if blank else "json",
        },
        "raw_line": original,
        "record": value,
        "number_tokens": numbers,
    }


def lines(path, key, req, tick):
    start = ordinal = 0
    with path.open("rb") as stream:
        while raw := stream.readline(req.max_line_bytes + 1):
            tick()
            ordinal += 1
            yield line_value(raw, key, ordinal, start, req, tick)
            start += len(raw)
