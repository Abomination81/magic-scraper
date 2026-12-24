"""Bounded JSON-shaped API documents, including a strict YAML scalar profile."""

import json
import math
import re

import yaml
from yaml.events import AliasEvent

MAX_BYTES = 2_000_000
MAX_NODES = 100_000
MAX_DEPTH = 64
ALLOWED_TAGS = {"tag:yaml.org,2002:" + name for name in ("str", "int", "float", "bool", "null", "map", "seq")}


class DocumentError(ValueError):
    pass


def pairs(values):
    result = {}
    for key, value in values:
        if not isinstance(key, str) or key in result:
            raise DocumentError("API document has a duplicate or non-string mapping key")
        result[key] = value
    return result


class DocumentLoader(yaml.SafeLoader):
    """No alias expansion or implicit dates, legacy booleans, merges or objects."""

    yaml_implicit_resolvers = {
        key: [(tag, pattern) for tag, pattern in values if tag.endswith(":str")]
        for key, values in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }

    def __init__(self, stream):
        super().__init__(stream)
        self.document_depth = self.document_nodes = 0

    def compose_node(self, parent, index):
        self.document_depth += 1
        self.document_nodes += 1
        try:
            if self.document_depth > MAX_DEPTH or self.document_nodes > MAX_NODES:
                raise DocumentError("API document nesting or node bound exceeded")
            if self.check_event(AliasEvent):
                raise DocumentError("YAML aliases are not expanded by the API document reader")
            event = self.peek_event()
            if event.tag is not None and event.tag not in ALLOWED_TAGS:
                raise DocumentError("Unsupported YAML tag in API document")
            return super().compose_node(parent, index)
        finally:
            self.document_depth -= 1

    def construct_mapping(self, node, deep=False):
        return pairs(
            (self.construct_object(key, deep=deep), self.construct_object(value, deep=deep))
            for key, value in node.value
        )


for tag, pattern, initial in (
    ("bool", r"^(?:true|false)$", "tf"),
    ("null", r"^(?:null|)$", ["n", ""]),
    ("int", r"^-?(?:0|[1-9][0-9]*)$", "-0123456789"),
    ("float", r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+(?:[eE][+-]?[0-9]+)?|[eE][+-]?[0-9]+)$", "-0123456789"),
):
    DocumentLoader.add_implicit_resolver("tag:yaml.org,2002:" + tag, re.compile(pattern), list(initial))


def validate_shape(value):
    stack, visited = [(value, 1)], 0
    while stack:
        item, depth = stack.pop()
        visited += 1
        if visited > MAX_NODES or depth > MAX_DEPTH:
            raise DocumentError("API document nesting or node bound exceeded")
        if isinstance(item, dict):
            if any(not isinstance(key, str) for key in item):
                raise DocumentError("API document mapping keys must be strings")
            stack.extend((child, depth + 1) for child in item.values())
            visited += len(item)
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
        elif isinstance(item, float):
            if not math.isfinite(item):
                raise DocumentError("API document contains a nonfinite number")
        elif item is not None and not isinstance(item, (str, int, bool)):
            raise DocumentError("API document contains a non-JSON value")
    return value


def read(text, syntax="json"):
    try:
        if len(text.encode("utf-8")) > MAX_BYTES:
            raise DocumentError("API document byte bound exceeded")
        if syntax == "json":
            result = json.loads(text, object_pairs_hook=pairs)
        elif syntax == "yaml":
            result = yaml.load(text, Loader=DocumentLoader)
        else:
            raise DocumentError("Unsupported API document encoding")
        return validate_shape(result)
    except (yaml.YAMLError, RecursionError, UnicodeError, TypeError, ValueError) as exc:
        if isinstance(exc, DocumentError):
            raise
        raise DocumentError("Malformed API document") from exc


def is_asyncapi(data):
    return (
        isinstance(data, dict)
        and "asyncapi" in data
        and (
            any(key in data for key in ("info", "channels", "operations", "servers"))
            or isinstance(data["asyncapi"], str)
            and re.match(r"^[0-9]+\.[0-9]+", data["asyncapi"]) is not None
        )
    )


def yaml_media(content_type):
    media = content_type.lower().split(";", 1)[0].strip()
    return media in {"application/yaml", "application/x-yaml", "text/yaml", "text/x-yaml"} or media.endswith(
        "+yaml"
    )


def yaml_document(url, content_type):
    """Use a declared YAML filename when a server supplies a generic media type."""
    from urllib.parse import urlsplit

    return yaml_media(content_type) or (
        "json" not in content_type.lower() and urlsplit(url).path.lower().endswith((".yaml", ".yml"))
    )
