"""Bounded OpenAPI runtime values, preserving missing values and exact JSON numbers."""

from dataclasses import dataclass, field
import json
import re
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

from .jsonl_reader import Number, original_value, parse
from .jsonl_spec import JSONLinesProblem
from .urls import SECRET

MISSING = object()
MAX_VALUE_BYTES = 2_000_000
MAX_EXPRESSION = 8000
HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
JSON_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?\Z")


@dataclass(frozen=True)
class Value:
    found: bool
    value: object = MISSING
    reason: str = ""

    @classmethod
    def missing(cls, reason):
        return cls(False, reason=reason)


@dataclass
class Exchange:
    url: str
    method: str
    status: int
    request_body: object = MISSING
    response_body: object = MISSING
    request_headers: list[tuple[str, str]] = field(default_factory=list)
    response_headers: list[tuple[str, str]] = field(default_factory=list)
    path_values: dict[str, str] = field(default_factory=dict)
    # Applicable parameter definitions, not every parameter anywhere in the document.
    parameters: list[dict] = field(default_factory=list)
    body_exclusions: dict[str, list[str]] = field(default_factory=dict)


def sensitive_url(value):
    if not isinstance(value, str) or not value.startswith(("http://", "https://")):
        return False
    try:
        parts = urlsplit(value)
        fields = parse_qsl(parts.query, keep_blank_values=True, max_num_fields=1000)
        fields += parse_qsl(parts.fragment.partition("?")[-1], keep_blank_values=True, max_num_fields=1000)
        return bool(parts.username or parts.password or any(SECRET.search(k) for k, _ in fields))
    except ValueError:
        return True


def sensitive_value(value):
    if isinstance(value, dict):
        return any(SECRET.search(k) or sensitive_value(v) for k, v in value.items())
    if isinstance(value, list):
        return any(sensitive_value(v) for v in value)
    return sensitive_url(value)


def read_json(text):
    """Use the existing faithful reader; Number is distinct from JSON string values."""
    try:
        raw = text.encode("utf-8")
    except UnicodeError:
        return Value.missing("invalid_utf8_body")
    if len(raw) > MAX_VALUE_BYTES:
        return Value.missing("body_byte_limit")
    limits = SimpleNamespace(max_depth=64, max_tokens=100_000, max_token_bytes=MAX_VALUE_BYTES)
    try:
        encoded, _ = parse(raw, limits, lambda: None)
    except JSONLinesProblem as exc:
        return Value.missing(str(exc))
    return Value(True, original_value(encoded))


def pointer_value(body, pointer):
    if body is MISSING:
        return Value.missing("body_unavailable")
    if len(pointer) > MAX_EXPRESSION or (pointer and not pointer.startswith("/")):
        return Value.missing("invalid_json_pointer")
    if re.search(r"~(?![01])", pointer):
        return Value.missing("invalid_json_pointer")
    parts = [] if pointer == "" else pointer[1:].split("/")
    if len(parts) > 64:
        return Value.missing("pointer_depth_limit")
    value = body
    for part in parts:
        # Runtime body pointers are JSON Pointers, not URI-reference fragments.
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict):
            if part not in value:
                return Value.missing("pointer_value_missing")
            value = value[part]
        elif isinstance(value, list):
            if not re.fullmatch(r"0|[1-9][0-9]*", part):
                return Value.missing("invalid_array_index")
            if len(part) > 9 or int(part) >= len(value):
                return Value.missing("pointer_value_missing")
            value = value[int(part)]
        else:
            return Value.missing("pointer_container_missing")
    return Value(True, value)


def declared(exchange, location, name):
    return any(
        parameter.get("in") == location
        and isinstance(parameter.get("name"), str)
        and (parameter["name"].lower() == name.lower() if location == "header" else parameter["name"] == name)
        for parameter in exchange.parameters
    )


def header_value(headers, name):
    if not HEADER_NAME.fullmatch(name):
        return Value.missing("invalid_header_name")
    if SECRET.search(name):
        return Value.missing("credential_header_requires_scoped_binding")
    values = [value for key, value in headers if key.lower() == name.lower()]
    if len(values) != 1:
        return Value.missing("header_value_missing" if not values else "ambiguous_header_value")
    return Value(True, values[0])


def atom(expression, exchange):
    if expression == "$url":
        return (
            Value.missing("credential_url_requires_scoped_binding")
            if sensitive_url(exchange.url)
            else Value(True, exchange.url)
        )
    if expression == "$method":
        return Value(True, exchange.method.upper())
    if expression == "$statusCode":
        return Value(True, str(exchange.status))
    for side in ("request", "response"):
        prefix = "$" + side + "."
        if not expression.startswith(prefix):
            continue
        suffix = expression[len(prefix) :]
        if suffix == "body" or suffix.startswith("body#"):
            pointer = suffix[5:] if suffix != "body" else ""
            if any(
                SECRET.search(part.replace("~1", "/").replace("~0", "~")) for part in pointer.split("/")[1:]
            ):
                return Value.missing("credential_body_requires_scoped_binding")
            if any(
                pointer == excluded
                or pointer.startswith(excluded + "/")
                or excluded.startswith(pointer + "/")
                or pointer == ""
                for excluded in exchange.body_exclusions.get(side, [])
            ):
                return Value.missing("credential_body_requires_scoped_binding")
            result = pointer_value(getattr(exchange, side + "_body"), pointer)
            return (
                Value.missing("credential_body_requires_scoped_binding")
                if result.found and sensitive_value(result.value)
                else result
            )
        if suffix.startswith("header."):
            name = suffix[7:]
            if side == "request" and not declared(exchange, "header", name):
                return Value.missing("undeclared_request_parameter")
            return header_value(getattr(exchange, side + "_headers"), name)
        if side == "request" and suffix.startswith(("path.", "query.")):
            location, name = suffix.split(".", 1)
            if not declared(exchange, location, name):
                return Value.missing("undeclared_request_parameter")
            if SECRET.search(name):
                return Value.missing("credential_parameter_requires_scoped_binding")
            if location == "path":
                return (
                    Value(True, exchange.path_values[name])
                    if name in exchange.path_values
                    else Value.missing("path_value_missing")
                )
            try:
                query = urlsplit(exchange.url).query
                if re.search(r"%(?![0-9A-Fa-f]{2})", query):
                    return Value.missing("invalid_query_encoding")
                pairs = parse_qsl(
                    query, keep_blank_values=True, encoding="utf-8", errors="strict", max_num_fields=1000
                )
            except (ValueError, UnicodeError):
                return Value.missing("invalid_or_oversized_query")
            values = [value for key, value in pairs if key == name]
            if len(values) != 1:
                return Value.missing("query_value_missing" if not values else "ambiguous_query_value")
            return Value(True, values[0])
        return Value.missing("unsupported_runtime_expression")
    return Value.missing("unknown_runtime_expression")


def json_text(value, depth=0):
    """Serialize evaluated values without routing decimal/exponent tokens through floats."""
    if depth > 64:
        raise ValueError("value_depth_limit")
    if isinstance(value, Number):
        if not JSON_NUMBER.fullmatch(value):
            raise ValueError("invalid_json_number")
        return str(value)
    if isinstance(value, list):
        return "[" + ",".join(json_text(v, depth + 1) for v in value) + "]"
    if isinstance(value, dict):
        if any(not isinstance(k, str) for k in value):
            raise ValueError("invalid_object_key")
        return (
            "{"
            + ",".join(
                json.dumps(k, ensure_ascii=False) + ":" + json_text(v, depth + 1) for k, v in value.items()
            )
            + "}"
        )
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def evaluate(expression, exchange):
    if not isinstance(expression, str) or isinstance(expression, Number):
        return Value(True, expression)
    try:
        size = len(expression.encode("utf-8"))
    except UnicodeError:
        return Value.missing("invalid_expression_unicode")
    if size > MAX_EXPRESSION:
        return Value.missing("expression_byte_limit")
    if expression.startswith("$"):
        return atom(expression, exchange)
    if "{$" not in expression:
        return Value(True, expression)
    cursor, parts, count = 0, [], 0
    while (start := expression.find("{$", cursor)) != -1:
        count += 1
        if count > 32:
            return Value.missing("embedded_expression_limit")
        end = expression.find("}", start + 2)
        if end < 0 or "{" in expression[start + 1 : end]:
            return Value.missing("invalid_embedded_expression")
        parts.append(expression[cursor:start])
        result = atom(expression[start + 1 : end], exchange)
        if not result.found:
            return result
        try:
            rendered = str(result.value) if isinstance(result.value, str) else json_text(result.value)
        except (ValueError, TypeError, UnicodeError):
            return Value.missing("unserializable_expression_value")
        parts.append(rendered)
        if sum(len(part) for part in parts) > MAX_EXPRESSION:
            return Value.missing("embedded_value_limit")
        cursor = end + 1
    parts.append(expression[cursor:])
    value = "".join(parts)
    if len(value.encode("utf-8")) > MAX_EXPRESSION:
        return Value.missing("embedded_value_limit")
    return Value(True, value)
