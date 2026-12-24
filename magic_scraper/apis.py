"""Static JS candidates + OpenAPI declarations + observed response contracts."""

from __future__ import annotations

import json
import re
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urljoin, urlsplit
from tree_sitter import Language, Parser
import tree_sitter_javascript

from .graph import SiteGraph
from .models import ApiOperation
from .urls import clean, digest, normalize_url, safe_url
from .js_static_values import StaticValues


@dataclass
class Candidate:
    url: str
    method: str = "GET"
    kind: str = "api"
    locator: str = ""
    unresolved: bool = False
    body: dict = field(default_factory=dict)


def js_candidates(source: str, base: str, *, asset_base: str | None = None) -> list[Candidate]:
    asset_base = asset_base or base
    parser = Parser(Language(tree_sitter_javascript.language()))
    data = source.encode()
    root = parser.parse(data).root_node
    values = StaticValues(data, root)
    text, value = values.text, values.value

    result = []
    stack = [root]
    while stack:
        node = stack.pop()
        stack.extend(reversed(node.named_children))
        if node.type == "import_statement":
            raw = value(node.child_by_field_name("source"))
            if isinstance(raw, str) and raw.startswith((".", "/", "http")):
                try:
                    result.append(
                        Candidate(
                            normalize_url(raw, asset_base),
                            kind="script",
                            locator=f"line:{node.start_point.row + 1}",
                        )
                    )
                except ValueError:
                    pass
        raw, method, kind, body = None, "GET", "api", {}
        if node.type in ("call_expression", "new_expression"):
            fn = text(node.child_by_field_name("function") or node.child_by_field_name("constructor"))
            args = node.child_by_field_name("arguments")
            args = args.named_children if args else []
            if not args:
                continue
            if fn in ("fetch", "window.fetch", "globalThis.fetch"):
                raw = value(args[0])
                options = value(args[1]) if len(args) > 1 else {}
                if isinstance(options, dict):
                    method = str(options.get("method", "GET")).upper()
                    parsed_body = options.get("body")
                    if isinstance(parsed_body, str):
                        try:
                            body = json.loads(parsed_body)
                        except ValueError:
                            pass
                elif options is not None:
                    method = "{EXPRESSION}"
            elif re.search(r"(?:^|\.)axios\.(get|post|put|patch|delete|head)$", fn):
                raw = value(args[0])
                method = fn.rsplit(".", 1)[-1].upper()
                if len(args) > 1 and method != "GET":
                    body = value(args[1])
            elif (
                fn.endswith(".open")
                and len(args) >= 2
                and str(value(args[0])).upper() in ("GET", "POST", "PUT", "DELETE", "PATCH")
            ):
                method, raw = str(value(args[0])).upper(), value(args[1])
            elif fn in ("WebSocket", "window.WebSocket", "EventSource", "window.EventSource"):
                raw = value(args[0])
                kind = "websocket" if "WebSocket" in fn else "sse"
            elif fn in ("import", "require"):
                raw, kind = value(args[0]), "script"
        elif node.type == "pair" and text(node.child_by_field_name("key")).strip("'\"") in ("path", "route"):
            raw, kind = value(node.child_by_field_name("value")), "route"
        if isinstance(raw, str) and raw and raw != "{expression}":
            if raw.startswith(("ws://", "wss://")) and kind == "websocket":
                url = raw
            else:
                try:
                    url = normalize_url(raw, asset_base if kind == "script" else base)
                except ValueError:
                    continue
            result.append(
                Candidate(
                    url,
                    method,
                    kind,
                    f"line:{node.start_point.row + 1}",
                    "{" in url or method == "{EXPRESSION}",
                    body if isinstance(body, dict) else {},
                )
            )
    for match in re.finditer(r"[#@]\s*sourceMappingURL\s*=\s*(\S+)", source):
        raw = match[1].rstrip("*/")
        if not raw.startswith("data:"):
            try:
                result.append(
                    Candidate(normalize_url(raw, asset_base), kind="sourcemap", locator="sourceMappingURL")
                )
            except ValueError:
                pass
    return result


def flatten(record: dict, prefix="") -> dict:
    result = {}
    for key, val in record.items():
        name = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(val, dict) and prefix.count(".") < 4:
            result.update(flatten(val, name))
        elif not isinstance(val, list):
            result[name] = val
    return result


def record_summary(data) -> dict:
    queues = deque([("$", data, 0)])
    candidates = []
    while queues:
        path, item, depth = queues.popleft()
        if depth > 6:
            continue
        if isinstance(item, list):
            rows = [x for x in item if isinstance(x, dict)]
            if rows:
                if all(isinstance(x.get("node"), dict) for x in rows):
                    rows, path = [x["node"] for x in rows], path + "[].node"
                candidates.append((path, rows))
        elif isinstance(item, dict):
            for key, val in item.items():
                if isinstance(val, (list, dict)):
                    queues.append((f"{path}.{key}", val, depth + 1))
    if not candidates and isinstance(data, dict) and data and not any(k in data for k in ("error", "errors")):
        if any(not isinstance(v, (dict, list)) and v is not None for v in data.values()):
            candidates.append(("$", [data]))
    if not candidates:
        return {"fields": [], "populated_fields": [], "count": 0, "row_path": "", "pagination": []}
    path, rows = max(candidates, key=lambda pair: len(pair[1]))
    fields, populated = set(), set()
    for row in rows:
        for key, value in flatten(row).items():
            fields.add(key)
            if value is not None and str(value).strip() and value != "[REDACTED]":
                populated.add(key)
    hints = []
    if isinstance(data, dict):
        for key in (
            "next",
            "next_cursor",
            "nextCursor",
            "cursor",
            "total",
            "count",
            "has_more",
            "has_next",
            "hasNext",
            "pageInfo",
            "links",
            "pagination",
        ):
            if key in data:
                hints.append(key)
    return {
        "fields": sorted(fields),
        "populated_fields": sorted(populated),
        "count": len(rows),
        "row_path": path,
        "pagination": hints,
    }


class ApiCatalog:
    def __init__(self, graph: SiteGraph, limit: int):
        self.graph, self.limit = graph, limit
        self.operations: dict[str, ApiOperation] = {}
        self.deferred = 0

    def add(
        self, candidate: Candidate, source: str, evidence: str, *, operation_name="", state="candidate"
    ) -> ApiOperation | None:
        params = parse_qsl(urlsplit(candidate.url).query, keep_blank_values=True)
        operation_name = operation_name or str(
            candidate.body.get("operationName") or dict(params).get("operationName") or ""
        )
        query = candidate.body.get("query") or dict(params).get("query") or dict(params).get("$query")
        gql_signature = digest(str(query)) if query else ""
        operation_type = ""
        if isinstance(query, str):
            try:
                from .graphql_ops import selected_operation

                _, selected = selected_operation({"query": query, "operationName": operation_name or None})
                operation_name = selected.name.value if selected.name else ""
                operation_type = selected.operation.value
            except ValueError:
                pass
        p = urlsplit(candidate.url)
        identity = "|".join(
            (
                candidate.method,
                f"{p.scheme}://{p.netloc}{p.path}",
                ",".join(sorted({k for k, _ in params})),
                operation_name,
                gql_signature,
                ",".join(sorted(candidate.body)),
            )
        )
        key = digest(identity)
        if key not in self.operations:
            if len(self.operations) >= self.limit:
                self.deferred += 1
                return None
            self.operations[key] = ApiOperation(
                id=key,
                url=safe_url(candidate.url),
                method=candidate.method,
                operation_name=operation_name,
                query_parameters=sorted({k for k, _ in params}),
                body_fields=sorted(candidate.body),
                unresolved=candidate.unresolved,
                request_shape={
                    "query_examples": [clean(dict(params))],
                    "body_example": clean(candidate.body),
                },
            )
        op = self.operations[key]
        if candidate.method not in ("GET", "HEAD", "OPTIONS") or (
            isinstance(query, str) and re.search(r"\bmutation\b", query)
        ):
            op.effect = "write" if candidate.method in ("PUT", "PATCH", "DELETE") else "unknown"
        if operation_type:
            op.effect = (
                "read"
                if operation_type == "query"
                else "write"
                if operation_type == "mutation"
                else "unknown"
            )
        if operation_type == "subscription":
            op.unresolved = True
        if state == "observed" and op.state == "candidate":
            op.state = state
        if source not in op.sources:
            op.sources.append(safe_url(source))
        if evidence not in op.evidence_ids:
            op.evidence_ids.append(evidence)
        example = clean(dict(params))
        examples = op.request_shape["query_examples"]
        if example not in examples and len(examples) < 5:
            examples.append(example)
        self.sync(op)
        return op

    def sync(self, op: ApiOperation):
        for proof in op.evidence_ids:
            self.graph.node(
                "api",
                op.url,
                key=op.id,
                label=f"{op.method} {op.operation_name or urlsplit(op.url).path}",
                state=op.state,
                evidence=proof,
                operation_id=op.id,
                fields=op.populated_fields,
                **(
                    {"stream_connection": op.stream.connection, "stream_protocol": op.stream.protocol}
                    if op.stream
                    else {}
                ),
            )

    def observe(self, op: ApiOperation, data, status: int, evidence: str, *, replay=False):
        op.status_code = status
        if not 200 <= status < 300 or (isinstance(data, dict) and (data.get("errors") or data.get("error"))):
            op.reason = "Response is not a successful data response"
            return
        from .api_documents import is_asyncapi
        from .openapi_spec import is_openapi

        if is_asyncapi(data) or is_openapi(data):
            op.response_kind = "application_state"
            op.response_fields = op.populated_fields = []
            op.record_count_observed = 0
            op.row_path = ""
            op.state = "observed"
            op.reason = (
                "AsyncAPI" if is_asyncapi(data) else "OpenAPI"
            ) + " declaration; schemas and message references are not dataset records"
            op.evidence_ids.append(evidence)
            self.sync(op)
            return
        summary = record_summary(data)
        op.response_fields = sorted(set(op.response_fields) | set(summary["fields"]))
        path = urlsplit(op.url).path.lower()
        if "/vizql/" in path and any(part in path for part in ("/startsession/", "/bootstrapsession/")):
            op.response_kind = "application_state"
            op.populated_fields = []
            op.record_count_observed = 0
            op.state = "observed"
            op.reason = "Tableau session/bootstrap state; dataset record fields require a platform adapter"
            op.evidence_ids.append(evidence)
            self.sync(op)
            return
        op.response_kind = (
            ("object" if summary["row_path"] == "$" and isinstance(data, dict) else "records")
            if summary["count"]
            else "empty"
        )
        op.populated_fields = sorted(set(op.populated_fields) | set(summary["populated_fields"]))
        op.record_count_observed = max(op.record_count_observed, summary["count"])
        op.row_path = summary["row_path"] or op.row_path
        op.pagination_hints = sorted(set(op.pagination_hints) | set(summary["pagination"]))
        op.evidence_ids.append(evidence)
        op.state = "validated" if replay and summary["count"] else "observed"
        op.reason = (
            "GET probe returned structured records; pagination and completeness unverified"
            if op.state == "validated"
            else "Observed response; independent replay not verified"
        )
        self.sync(op)


def openapi_candidates(spec: dict, spec_url: str) -> list[tuple[Candidate, str]]:
    if not (spec.get("openapi") or spec.get("swagger")):
        return []
    servers = spec.get("servers") or []
    if not isinstance(servers, list) or (servers and not isinstance(servers[0], dict)):
        raise ValueError("Invalid OpenAPI servers")
    if not isinstance(spec.get("paths") or {}, dict):
        raise ValueError("Invalid OpenAPI paths")
    base = (
        urljoin(spec_url, servers[0].get("url", "/"))
        if servers
        else urljoin(spec_url, spec.get("basePath", "/"))
    )
    if spec.get("host"):
        base = f"{(spec.get('schemes') or ['https'])[0]}://{spec['host']}{spec.get('basePath', '')}"
    result = []
    for path, methods in (spec.get("paths") or {}).items():
        if not isinstance(methods, dict):
            continue
        for method, operation in methods.items():
            if method.lower() not in (
                "get",
                "post",
                "put",
                "patch",
                "delete",
                "head",
                "options",
            ) or not isinstance(operation, dict):
                continue
            try:
                url = normalize_url(base.rstrip("/") + "/" + path.lstrip("/"))
            except ValueError:
                continue
            parameters = [*(methods.get("parameters") or []), *(operation.get("parameters") or [])]
            required = [
                p["name"]
                for p in parameters
                if isinstance(p, dict)
                and p.get("in") == "query"
                and p.get("required")
                and isinstance(p.get("name"), str)
            ]
            if required:
                from urllib.parse import urlencode

                url += ("&" if "?" in url else "?") + urlencode(
                    {name: "{" + name + "}" for name in required}, safe="{}"
                )
            c = Candidate(url, method.upper(), locator=f"paths.{path}.{method}", unresolved="{" in url)
            result.append((c, operation.get("operationId", "")))
    return result
