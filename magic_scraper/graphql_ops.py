"""Parse selected GraphQL operations; infer variable bindings from query AST evidence."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from graphql import get_operation_ast, parse
from graphql.language import (
    FieldNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    InlineFragmentNode,
    VariableNode,
    OperationType,
)


def selected_operation(body):
    try:
        query = body.get("query")
        if not isinstance(query, str) or len(query) > 150_000:
            raise ValueError()
        document = parse(query, max_tokens=20000)
        operation = get_operation_ast(document, body.get("operationName"))
        if operation is None:
            raise ValueError()
        if body.get("variables") is not None and not isinstance(body["variables"], dict):
            raise ValueError()
        return document, operation
    except Exception:
        raise ValueError("A valid, unambiguous GraphQL query operation is required") from None


def query_operation(body):
    document, operation = selected_operation(body)
    if operation.operation != OperationType.QUERY:
        raise ValueError("Only GraphQL query operations can be collected")
    return document, operation


def request_kind(url, body, *, allow_read_post=False):
    from .socrata_spec import endpoint, soda3_body

    if endpoint(url) and endpoint(url)[0] == "3.0":
        soda3_body(body)
        return "socrata"
    query = body.get("query") if isinstance(body, dict) else None
    graph = (
        urlsplit(url).path.rstrip("/").lower().endswith("graphql")
        or (
            isinstance(query, str)
            and re.match(r"\s*(?:#|\{|query\b|mutation\b|subscription\b|fragment\b)", query)
        )
        or isinstance(body.get("extensions"), dict)
        and "persistedQuery" in body["extensions"]
    )
    if graph:
        query_operation(body)
        return "graphql"
    if not allow_read_post:
        raise ValueError("JSON POST collection requires explicit read_only=true")
    return "json"


def connection_bindings(body, row_path=None):
    document, operation = query_operation(body)
    fragments = {d.name.value: d for d in document.definitions if isinstance(d, FragmentDefinitionNode)}
    target = row_path.rsplit("/", 1)[0] if row_path else None
    choices = []

    def walk(selection, path, depth=0, seen=frozenset()):
        if not selection or depth > 20:
            return
        for item in selection.selections:
            if isinstance(item, FragmentSpreadNode):
                name = item.name.value
                if name in fragments and name not in seen:
                    walk(fragments[name].selection_set, path, depth + 1, seen | {name})
            elif isinstance(item, InlineFragmentNode):
                walk(item.selection_set, path, depth + 1, seen)
            elif isinstance(item, FieldNode):
                name = (item.alias or item.name).value
                current = path + "/" + name
                args = {
                    a.name.value: "/variables/" + a.value.name.value
                    for a in (item.arguments or ())
                    if isinstance(a.value, VariableNode)
                }
                if "after" in args and (target is None or target == current):
                    choices.append(
                        {"cursor_body_path": args["after"], "limit_body_path": args.get("first", "")}
                    )
                walk(item.selection_set, current, depth + 1, seen)

    walk(operation.selection_set, "/data")
    return choices[0] if len(choices) == 1 else {}
