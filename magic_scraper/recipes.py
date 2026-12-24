"""Versioned read API contracts and evidence-based pagination inference."""

from __future__ import annotations

import json
import copy
import re
from collections import deque
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from pydantic import Field, field_validator, model_validator, model_serializer

from .discovery import WRITE
from .models import ApiOperation, Model
from .urls import fetch_url, normalize_url
from .graphql_ops import request_kind, connection_bindings
from .tableau_spec import TableauQuery

MISSING = object()


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _pointer_parts(path):
    if not isinstance(path, str) or not path.startswith("/") or re.search(r"~(?![01])", path):
        raise ValueError("Invalid JSON Pointer")
    return [part.replace("~1", "/").replace("~0", "~") for part in path[1:].split("/")]


def _array_index(part):
    # JSON Pointer array indices are unsigned ASCII decimals without leading zeros.
    if not re.fullmatch(r"0|[1-9][0-9]*", part):
        raise ValueError("Invalid JSON Pointer array index")
    return int(part)


def pointer(data, path, default=MISSING):
    if path == "":
        return data
    if path is None:
        return default
    try:
        for part in _pointer_parts(path):
            data = data[_array_index(part)] if isinstance(data, list) else data[part]
        return data
    except (KeyError, IndexError, TypeError, ValueError):
        return default


def escape(part):
    return str(part).replace("~", "~0").replace("/", "~1")


def query_set(url, name, value):
    p = urlsplit(url)
    pairs = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k != name]
    if value is not None:
        pairs.append((name, str(value)))
    return urlunsplit((p.scheme, p.netloc, p.path, urlencode(pairs), ""))


class CollectionRecipe(Model):
    schema_version: Literal[1] = 1
    adapter: Literal["auto", "generic", "arcgis", "socrata", "tableau"] = "auto"
    tableau: TableauQuery | None = None
    tableau_state_hash: str = Field(default="", pattern=r"^(?:[a-f0-9]{64})?$")
    url: str = Field(max_length=8000)
    method: Literal["GET", "POST"] = "GET"
    read_only: bool = False
    request_ref: str = Field(default="", max_length=64)
    access_binding: str = Field(default="", pattern=r"^(?:[a-f0-9]{64})?$")
    json_body: dict | None = None
    form_body: dict[str, str] | None = None
    body_encoding: Literal["json", "form"] = "json"
    page_body_path: str = ""
    limit_body_path: str = ""
    cursor_body_path: str = ""
    source_operation_id: str = ""
    row_path: str | None = None  # JSON Pointer; empty means root array.
    item_path: str = ""
    key_paths: list[str] = Field(default_factory=list, max_length=8)
    required_fields: list[str] = Field(default_factory=list, max_length=50)
    pagination: Literal["auto", "single", "next", "cursor", "offset", "page", "link"] = "auto"
    next_path: str | None = None
    total_path: str | None = None
    has_more_path: str | None = None
    snapshot_path: str | None = None
    page_param: str = Field(default="", max_length=100)
    limit_param: str = Field(default="", max_length=100)
    cursor_param: str = Field(default="cursor", max_length=100)
    page_size: int = Field(default=500, ge=1, le=100_000)
    start: int | None = Field(default=None, ge=0)
    expected_count: int | None = Field(default=None, ge=0)

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        if not self.access_binding:
            value.pop("access_binding", None)
        if not self.tableau_state_hash:
            value.pop("tableau_state_hash", None)
        if self.form_body is None:
            value.pop("form_body", None)
        if self.body_encoding == "json":
            value.pop("body_encoding", None)
        return value

    @field_validator("url")
    @classmethod
    def valid_url(cls, value):
        value = fetch_url(normalize_url(value))
        if WRITE.search(value) or "[REDACTED]" in value or re.search(r"%5Bredacted%5D", value, re.I):
            raise ValueError("Recipe needs a concrete read URL, not a write route or redacted credential")
        if "{" in value or "}" in value:
            raise ValueError("Resolve URL template parameters before collection")
        query = dict(parse_qsl(urlsplit(value).query)).get("query", "")
        if query.startswith("[GraphQL document omitted"):
            raise ValueError("A redacted GraphQL document cannot be compiled into a replay recipe")
        if re.search(r"\b(mutation|subscription)\b", query):
            raise ValueError("This collector supports read-only GET operations")
        return value

    @model_validator(mode="after")
    def valid_paths(self):
        if self.tableau_state_hash:
            from .tableau_spec import is_view

            if self.method != "GET" or not is_view(self.url) or self.adapter not in {"auto", "tableau"}:
                raise ValueError("An inventory state hash requires a Tableau view reader")
        for p in [
            self.row_path,
            self.item_path,
            self.next_path,
            self.total_path,
            self.has_more_path,
            self.snapshot_path,
            *self.key_paths,
            *self.required_fields,
            self.page_body_path,
            self.limit_body_path,
            self.cursor_body_path,
        ]:
            if p is not None and (
                len(p) > 1000 or (p and not p.startswith("/")) or re.search(r"~(?![01])", p)
            ):
                raise ValueError("Record and metadata paths must be JSON Pointers (for example /data/items)")
        if self.pagination in ("next", "cursor") and self.next_path is None:
            raise ValueError("Explicit next/cursor pagination requires next_path")
        if self.pagination == "cursor" and not self.cursor_param:
            raise ValueError("Cursor pagination requires cursor_param")
        if self.method == "GET" and (
            self.json_body is not None
            or self.form_body is not None
            or self.body_encoding != "json"
            or self.request_ref
            or self.page_body_path
            or self.cursor_body_path
        ):
            raise ValueError("Body templates and pagination require POST")
        if self.method == "POST":
            if sum((self.json_body is not None, self.form_body is not None, bool(self.request_ref))) != 1:
                raise ValueError("POST requires exactly one json_body, form_body or request_ref")
            if self.form_body is not None:
                self.body_encoding = "form"
            if self.body_encoding == "form" and self.json_body is not None:
                raise ValueError("Form requests use form_body or a private form template")
            if self.body_encoding == "form" and self.adapter not in ("auto", "arcgis"):
                raise ValueError("Form replay requires the ArcGIS native collector")
            if self.pagination in ("next", "link"):
                raise ValueError("POST continuation must keep its endpoint and change body variables")
            if self.json_body is not None:
                validate_body(self.url, self.json_body, self.read_only)
            if self.form_body is not None:
                validate_body(self.url, self.form_body, self.read_only, "form")
        return self


def compile_operation(
    operation: ApiOperation, *, allow_read_post=False, requests_dir=None
) -> CollectionRecipe:
    if operation.stream is not None or operation.response_kind == "stream":
        raise ValueError(
            "Stream observations use saved event artifacts or browser capture, not a pagination recipe"
        )
    if len(operation.request_shape.get("captured_request_refs", [])) > 1:
        raise ValueError("Multiple concrete POST requests were captured; select an exact capture")
    bindings = operation.request_shape.get("access_bindings", [])
    if len(bindings) > 1:
        raise ValueError("Multiple credential contexts were captured; select an exact capture or recipe")
    if operation.method == "GET" and "tableau" in operation.request_shape:
        from .tableau_spec import is_view

        if operation.unresolved or operation.effect == "write" or not is_view(operation.url):
            raise ValueError("Concrete Tableau published view required")
        return CollectionRecipe(
            url=operation.url,
            adapter="tableau",
            tableau=TableauQuery.model_validate(operation.request_shape["tableau"]),
            source_operation_id=operation.id,
            access_binding=bindings[0] if bindings else "",
        )
    if (
        operation.method not in ("GET", "POST")
        or (operation.effect == "write" and operation.method == "GET")
        or operation.unresolved
    ):
        raise ValueError("Select a concrete read-only operation")
    if operation.response_kind in ("application_state", "object"):
        raise ValueError("Operation describes application state or a single object, not a record collection")
    path = operation.row_path
    item_path = ""
    if "[]" in path:
        path, item = path.split("[]", 1)
        if not re.fullmatch(r"(?:\.[\w-]+)*", item):
            raise ValueError("Use an explicit JSON Pointer for this record path")
        item_path = item.replace(".", "/")
    if path and not re.fullmatch(r"\$(?:\.[\w-]+)*", path):
        raise ValueError("Use an explicit JSON Pointer for this record path")
    extra = {}
    if operation.method == "POST":
        if not operation.request_ref:
            raise ValueError("POST compilation requires a captured private request template")
        from .request_templates import load_request

        template = load_request(operation.request_ref, requests_dir)
        if template["url"] != operation.url or template["method"] != "POST":
            raise ValueError("Request template does not match this catalog operation")
        encoding = template.get("body_encoding", "json")
        kind = validate_body(operation.url, template["body"], allow_read_post, encoding)
        extra = dict(
            method="POST",
            read_only=allow_read_post or kind in ("graphql", "socrata", "arcgis"),
            request_ref=operation.request_ref,
            body_encoding=encoding,
        )
    return CollectionRecipe(
        url=operation.url,
        source_operation_id=operation.id,
        row_path=path[1:].replace(".", "/") if path else None,
        item_path=item_path,
        access_binding=operation.request_shape.get("access_binding", bindings[0] if bindings else ""),
        **extra,
    )


def initial_plan(recipe: CollectionRecipe, body=None):
    plan = recipe.model_dump()
    plan["inferences"] = []
    if recipe.method == "POST":
        body = (
            body
            if body is not None
            else (recipe.form_body if recipe.body_encoding == "form" else recipe.json_body)
        )
        kind = validate_body(recipe.url, body, recipe.read_only, recipe.body_encoding)
        if kind == "arcgis":
            return plan  # Native ID reconciliation controls its own partitions.
        if kind == "graphql":
            if any(
                plan[p] and not plan[p].startswith("/variables/")
                for p in ("cursor_body_path", "page_body_path", "limit_body_path")
            ):
                raise ValueError("GraphQL body pagination must change variables, not the operation document")
            bindings = connection_bindings(body, recipe.row_path)
            for name, value in bindings.items():
                if not plan[name]:
                    plan[name] = value
        if plan["pagination"] == "auto" and plan["cursor_body_path"]:
            plan["pagination"] = "cursor" if plan["next_path"] is not None else "auto"
        if plan["pagination"] == "auto" and not plan["cursor_body_path"]:
            candidates = [
                (mode, prefix + "/" + name)
                for prefix in ("", "/pagination")
                for mode, names in (("offset", ("offset", "skip")), ("page", ("page", "pageNumber")))
                for name in names
                if type(pointer(body, prefix + "/" + name)) is int
            ]
            if len(candidates) > 1:
                raise ValueError("Ambiguous body pagination; supply explicit pagination and page_body_path")
            if candidates:
                plan["pagination"], plan["page_body_path"] = candidates[0]
                plan["inferences"].append("pagination_from_body_parameter")
        if plan["pagination"] in ("offset", "page"):
            if not plan["page_body_path"]:
                raise ValueError("POST page/offset pagination requires page_body_path")
            plan["start"] = (
                recipe.start if recipe.start is not None else (0 if plan["pagination"] == "offset" else 1)
            )
        return plan
    pairs = dict(parse_qsl(urlsplit(recipe.url).query, keep_blank_values=True))
    if plan["pagination"] == "auto":
        for mode, names in (
            ("offset", ("$offset", "offset", "skip")),
            ("page", ("page", "_page", "pageNumber")),
        ):
            name = next((n for n in names if re.fullmatch(r"\d{1,18}", pairs.get(n, ""))), None)
            if name:
                plan.update(pagination=mode, page_param=name)
                plan["inferences"].append("pagination_from_query_parameter")
                break
    if plan["pagination"] in ("offset", "page"):
        plan["page_param"] = plan["page_param"] or ("offset" if plan["pagination"] == "offset" else "page")
        plan["limit_param"] = plan["limit_param"] or next(
            (n for n in ("$limit", "limit", "_limit", "page_size", "per_page", "pageSize") if n in pairs), ""
        )
        plan["start"] = (
            plan["start"] if plan["start"] is not None else (0 if plan["pagination"] == "offset" else 1)
        )
        plan["url"] = query_set(plan["url"], plan["page_param"], plan["start"])
        if plan["limit_param"]:
            # Keep an observed page size unless the recipe explicitly chooses its parameter.
            size = (
                recipe.page_size if recipe.limit_param else pairs.get(plan["limit_param"], recipe.page_size)
            )
            plan["url"] = query_set(plan["url"], plan["limit_param"], size)
    elif plan["pagination"] == "cursor":
        plan["url"] = query_set(plan["url"], plan["cursor_param"], None)
    return plan


def find_rows(data):
    if isinstance(data, list):
        if (
            len(data) == 2
            and isinstance(data[0], dict)
            and isinstance(data[1], list)
            and any(k in data[0] for k in ("page", "pages", "per_page", "total"))
        ):
            return "/1"
        return ""
    found = []
    todo = deque([("", data, 0)])
    examined = 0
    while todo and examined < 10_000:
        path, value, depth = todo.popleft()
        examined += 1
        if depth > 8:
            continue
        if isinstance(value, list) and (not value or all(isinstance(v, dict) for v in value)):
            found.append(path)
        elif isinstance(value, dict):
            for key, item in value.items():
                if isinstance(item, (list, dict)):
                    todo.append((path + "/" + escape(key), item, depth + 1))
    preferred = [
        p
        for p in found
        if p.rsplit("/", 1)[-1]
        in ("data", "items", "results", "records", "rows", "features", "edges", "nodes")
    ]
    choices = preferred or found
    if len(choices) != 1:
        raise ValueError("ambiguous_or_missing_record_array: specify row_path")
    return choices[0]


def link_next(headers):
    return httpx.Response(200, headers=headers).links.get("next", {}).get("url")


def learn_plan(plan, data, headers, body=None):
    plan = dict(plan)
    plan["inferences"] = list(plan["inferences"])
    if plan["row_path"] is None:
        plan["row_path"] = find_rows(data)
        plan["inferences"].append("record_array_from_response_shape")
    if plan.get("method") == "POST" and body is not None:
        kind = validate_body(plan["url"], body, plan["read_only"])
        if kind == "graphql":
            parent = plan["row_path"].rsplit("/", 1)[0]
            for name, value in connection_bindings(body, plan["row_path"]).items():
                if not plan[name]:
                    plan[name] = value
            info = parent + "/pageInfo"
            if isinstance(pointer(data, info), dict):
                if not plan["cursor_body_path"] and plan["pagination"] == "auto":
                    raise ValueError("GraphQL cursor variable binding missing or ambiguous")
                if plan["pagination"] == "auto":
                    plan["pagination"] = "cursor"
                if plan["next_path"] is None:
                    plan["next_path"] = info + "/endCursor"
                if plan["has_more_path"] is None:
                    plan["has_more_path"] = info + "/hasNextPage"
                if plan["total_path"] is None and type(pointer(data, parent + "/totalCount")) is int:
                    plan["total_path"] = parent + "/totalCount"
                plan["inferences"].append("graphql_connection_page_info")
            if plan["row_path"].endswith("/edges") and not plan["item_path"]:
                edges = pointer(data, plan["row_path"])
                if edges and all(isinstance(e, dict) and isinstance(e.get("node"), dict) for e in edges):
                    plan["item_path"] = "/node"
    if plan["pagination"] == "auto":
        for path in ("/next", "/links/next/href", "/links/next", "/pagination/next"):
            value = pointer(data, path)
            if value is None or (
                isinstance(value, str) and value.startswith(("http://", "https://", "/", "?"))
            ):
                plan.update(pagination="next", next_path=path)
                break
        if plan["pagination"] == "auto":
            for path in ("/next_cursor", "/nextCursor", "/pagination/next_cursor", "/meta/next_cursor"):
                if pointer(data, path) is not MISSING:
                    plan.update(pagination="cursor", next_path=path)
                    break
        if plan["pagination"] == "auto":
            if link_next(headers):
                plan["pagination"] = "link"
            else:
                for path in ("/page", "/pagination/page", "/meta/page", "/0/page"):
                    value = pointer(data, path)
                    if type(value) is int and value >= 0:
                        plan.update(pagination="page", page_param=plan["page_param"] or "page", start=value)
                        break
                if plan["pagination"] == "auto":
                    plan["pagination"] = "single"
        plan["inferences"].append("pagination_from_response:" + plan["pagination"])
    if plan["total_path"] is None:
        for path in ("/total", "/total_count", "/totalCount", "/pagination/total", "/meta/total", "/0/total"):
            value = pointer(data, path)
            if type(value) is int and value >= 0:
                plan["total_path"] = path
                break
    if plan["has_more_path"] is None:
        for path in (
            "/has_more",
            "/hasMore",
            "/has_next",
            "/hasNext",
            "/pagination/has_more",
            "/pagination/has_next",
        ):
            if type(pointer(data, path)) is bool:
                plan["has_more_path"] = path
                break
    rows = extract_rows(plan, data)
    if plan.get("method") == "POST":
        if plan["pagination"] in ("next", "link"):
            raise ValueError("POST URL continuation requires a separate endpoint contract")
        if plan["pagination"] == "cursor" and not plan["cursor_body_path"]:
            paths = [
                p for p in ("/cursor", "/after", "/pagination/cursor") if pointer(body, p) is not MISSING
            ]
            if len(paths) != 1:
                raise ValueError("POST cursor pagination requires cursor_body_path")
            plan["cursor_body_path"] = paths[0]
        if plan["pagination"] in ("offset", "page") and not plan["page_body_path"]:
            raise ValueError("POST pagination requires page_body_path")
    if not plan["key_paths"] and rows:
        for path in ("/id", "/_id", "/uuid", "/OBJECTID", "/attributes/OBJECTID"):
            values = [pointer(row, path) for row in rows]
            if all(type(v) in (str, int) and v != "" for v in values) and len(
                {canonical(v) for v in values}
            ) == len(rows):
                plan["key_paths"] = [path]
                plan["inferences"].append("record_key_from_sample:" + path)
                break
    return plan


def extract_rows(plan, data):
    rows = pointer(data, plan["row_path"])
    if not isinstance(rows, list):
        raise ValueError("record_array_missing_or_changed")
    if plan["item_path"]:
        rows = [pointer(row, plan["item_path"]) for row in rows]
        if any(row is MISSING for row in rows):
            raise ValueError("record_item_path_missing")
    return rows


def metadata(plan, data):
    result = {}
    for name in ("total", "has_more", "snapshot"):
        path = plan[name + "_path"]
        if path is None:
            result[name] = None
            continue
        value = pointer(data, path)
        if value is MISSING:
            raise ValueError(name + "_metadata_missing")
        if name == "total" and (type(value) is not int or value < 0):
            raise ValueError("invalid_total")
        if name == "has_more" and type(value) is not bool:
            raise ValueError("invalid_has_more")
        if name == "snapshot" and (type(value) not in (str, int) or value == ""):
            raise ValueError("invalid_snapshot_marker")
        result[name] = value
    return result


def continuation(plan, data, headers, current_url, row_count, meta):
    mode = plan["pagination"]
    if meta["has_more"] is False:
        return None, "has_more_false"
    if mode == "single":
        if meta["has_more"] is True:
            raise ValueError("more_records_reported_but_pagination_unknown")
        return None, "single_response_only"
    if mode == "link":
        value = link_next(headers)
    elif mode in ("next", "cursor"):
        value = pointer(data, plan["next_path"])
        if value is MISSING:
            raise ValueError("continuation_field_missing")
    else:
        value = None
    if mode in ("link", "next", "cursor"):
        if value is None or value == "":
            if meta["has_more"] is True:
                raise ValueError("has_more_without_continuation")
            return None, "continuation_exhausted"
        if type(value) not in (str, int) or len(str(value)) > 8000:
            raise ValueError("invalid_continuation")
        target = (
            query_set(plan["url"], plan["cursor_param"], value)
            if mode == "cursor"
            else normalize_url(str(value), current_url)
        )
        return target, ""
    raw_position = dict(parse_qsl(urlsplit(current_url).query)).get(plan["page_param"], str(plan["start"]))
    if not re.fullmatch(r"\d{1,18}", raw_position):
        raise ValueError("invalid_page_position")
    position = int(raw_position)
    if not row_count:
        if meta["has_more"] is True:
            raise ValueError("empty_page_with_has_more")
        return None, "empty_page"
    return query_set(current_url, plan["page_param"], position + (row_count if mode == "offset" else 1)), ""


POST_FIELDS = {
    "method",
    "read_only",
    "request_ref",
    "json_body",
    "page_body_path",
    "limit_body_path",
    "cursor_body_path",
}


def recipe_identity(recipe):
    # Preserve the identity of existing a3-a5 GET jobs when new default fields are added.
    values = recipe.model_dump()
    if not recipe.access_binding:
        values.pop("access_binding", None)
    if recipe.tableau is None:
        values.pop("tableau")
    if recipe.adapter in ("auto", "generic"):
        values.pop("adapter")
    if recipe.adapter == "auto" and (recipe.method == "GET" or recipe.body_encoding == "form"):
        from .arcgis_spec import is_layer
        from .tableau_spec import is_view

        if is_layer(recipe.url):
            values["adapter"] = "arcgis"
        elif is_view(recipe.url):
            values["adapter"] = "tableau"
    if recipe.adapter == "auto":
        from .socrata_spec import endpoint

        if endpoint(recipe.url):
            values["adapter"] = "socrata"
    if recipe.method == "GET":
        values = {k: v for k, v in values.items() if k not in POST_FIELDS}
    return canonical(values)


def validate_body(url, body, read_only, body_encoding="json"):
    if not isinstance(body, dict) or len(canonical(body).encode()) > 200_000:
        raise ValueError("POST body must be a JSON object of at most 200 KB")
    if "[REDACTED]" in canonical(body) or "[GraphQL document omitted" in canonical(body):
        raise ValueError("A redacted request cannot be replayed")
    if body_encoding == "form":
        from .arcgis_spec import is_layer
        from .arcgis_credentials import separate

        if not is_layer(url):
            raise ValueError("Form replay requires a recognized ArcGIS read endpoint")
        if separate(url, "POST", body, "form")[2]:
            raise ValueError("Form credentials must use a scoped profile binding")
        return "arcgis"
    return request_kind(url, body, allow_read_post=read_only)


def resolved_body(recipe, requests_dir=None):
    if recipe.method == "GET":
        return None
    if recipe.request_ref:
        from .request_templates import load_request

        value = load_request(recipe.request_ref, requests_dir)
        if value["url"] != recipe.url or value["method"] != recipe.method:
            raise ValueError("Request template endpoint/method mismatch")
        if value.get("body_encoding", "json") != recipe.body_encoding:
            raise ValueError("Request template encoding mismatch")
        body = value["body"]
    else:
        body = recipe.form_body if recipe.body_encoding == "form" else recipe.json_body
    validate_body(recipe.url, body, recipe.read_only, recipe.body_encoding)
    return body


def pointer_set(data, path, value):
    result = copy.deepcopy(data)
    current = result
    try:
        parts = _pointer_parts(path)
        for part in parts[:-1]:
            if isinstance(current, list):
                current = current[_array_index(part)]
            else:
                if current.get(part) is None:
                    current[part] = {}
                current = current[part]
        current[_array_index(parts[-1]) if isinstance(current, list) else parts[-1]] = value
    except (ValueError, TypeError, IndexError, AttributeError):
        raise ValueError("Body pagination path is incompatible with request structure") from None
    return result


def initial_body(plan, body):
    if body is None:
        return None
    value = copy.deepcopy(body)
    if plan["page_body_path"] and plan["pagination"] in ("offset", "page"):
        value = pointer_set(value, plan["page_body_path"], plan["start"])
    if plan["cursor_body_path"]:
        value = pointer_set(value, plan["cursor_body_path"], None)
    return value


def request_identity(url, body=None):
    return url if body is None else canonical([url, body])


def body_continuation(plan, data, current_url, body, row_count, meta):
    if meta["has_more"] is False:
        return None, None, "has_more_false"
    mode = plan["pagination"]
    if mode == "single":
        if meta["has_more"] is True:
            raise ValueError("more_records_reported_but_pagination_unknown")
        return None, None, "single_response_only"
    path = plan["cursor_body_path"] if mode == "cursor" else plan["page_body_path"]
    if not path:
        raise ValueError("POST pagination body path missing")
    if mode == "cursor":
        value = pointer(data, plan["next_path"])
        if value is MISSING:
            raise ValueError("continuation_field_missing")
        if value is None or value == "":
            if meta["has_more"] is True:
                raise ValueError("has_more_without_continuation")
            return None, None, "continuation_exhausted"
        if type(value) not in (str, int) or len(str(value)) > 8000:
            raise ValueError("invalid_continuation")
    elif mode in ("offset", "page"):
        if not row_count:
            if meta["has_more"] is True:
                raise ValueError("empty_page_with_has_more")
            return None, None, "empty_page"
        previous = pointer(body, path)
        if type(previous) is not int or previous < 0:
            raise ValueError("invalid_body_page_position")
        value = previous + (row_count if mode == "offset" else 1)
    else:
        raise ValueError("Unsupported POST continuation mode")
    return current_url, pointer_set(body, path, value), ""
