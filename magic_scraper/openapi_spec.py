"""Declared OpenAPI operations, provider callbacks and response relationships."""

import base64
import json
import re
from urllib.parse import urlencode, urljoin, urlsplit

from .api_documents import DocumentError, MAX_BYTES, read
from .asyncapi_refs import pointer
from .api_snapshot import ContractSnapshot, sha
from .openapi_refs import OpenAPIResolver
from .openapi_schema import summarize
from .urls import normalize_url, safe_url

METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")


def is_openapi(data):
    return (
        isinstance(data, dict)
        and "openapi" in data
        and (
            any(key in data for key in ("info", "paths", "webhooks", "components"))
            or isinstance(data["openapi"], str)
            and re.match(r"^[0-9]+\.[0-9]+", data["openapi"]) is not None
        )
    )


class OpenAPIParser(OpenAPIResolver):
    def __init__(self, document, source_url, max_operations, max_entities):
        super().__init__(document, source_url)
        self.max_operations, self.max_entities = max_operations, max_entities
        self.entities, self.relations, self.links = {}, [], []
        self.operation_count = self.operations_omitted = self.entities_omitted = self.entity_bytes = 0
        self.entity_capacity_exhausted = False

    def full(self):
        if (
            self.entity_capacity_exhausted
            or len(self.entities) >= self.max_entities
            or self.entity_bytes >= 4_000_000
        ):
            self.issue("", "entity_limit")
            self.entities_omitted += 1
            return True
        return False

    def add(self, kind, at, definition, **details):
        row = {
            "kind": kind,
            "pointer": at,
            "definition_pointer": definition,
            "state": "declared",
            **details,
        }
        size = len(json.dumps(row, ensure_ascii=False).encode())
        if at not in self.entities and (
            len(self.entities) >= self.max_entities or self.entity_bytes + size > 4_000_000
        ):
            self.issue(at, "entity_limit")
            self.entities_omitted += 1
            self.entity_capacity_exhausted = True
            return None
        self.entities[at] = row
        self.entity_bytes += size
        return at

    def link(self, source, target, relation):
        if source not in self.entities or target not in self.entities:
            return
        value = {"source": source, "target": target, "relation": relation}
        if value in self.relations:
            return
        if len(self.relations) >= 8000:
            self.issue(source, "relation_limit")
            return
        self.relations.append(value)

    def update(self, at, details):
        previous = self.entities[at]
        revised = {**previous, **details}
        delta = len(json.dumps(revised, ensure_ascii=False).encode()) - len(
            json.dumps(previous, ensure_ascii=False).encode()
        )
        if self.entity_bytes + delta > 4_000_000:
            self.issue(at, "entity_metadata_byte_limit")
            self.entity_capacity_exhausted = True
            return False
        self.entities[at] = revised
        self.entity_bytes += delta
        return True

    def metadata(self, obj):
        result = {
            name: obj.value[name][:300]
            for name in ("summary", "description")
            if isinstance(obj.value.get(name), str)
        }
        if "operationId" in obj.value:
            identity = obj.value["operationId"]
            if isinstance(identity, str) and len(identity) <= 8192:
                result["operationId"] = identity
            else:
                self.issue(obj.location("operationId"), "invalid_or_oversized_operation_id")
        return result

    def parameters(self, path_item, operation):
        result = {}
        for owner in (path_item, operation):
            values = owner.value.get("parameters", [])
            if not isinstance(values, list):
                self.issue(owner.location("parameters"), "expected_parameter_array")
                continue
            if len(values) > 128:
                self.issue(owner.location("parameters"), "parameter_summary_limit")
            seen = set()
            for index, value in enumerate(values[:128]):
                at = pointer(owner.location("parameters"), index)
                obj = self.object(value, at)
                if obj is None:
                    continue
                name, location = obj.value.get("name"), obj.value.get("in")
                if (
                    not isinstance(name, str)
                    or len(name) > 1000
                    or not isinstance(location, str)
                    or location not in {"path", "query", "header", "cookie"}
                ):
                    self.issue(at, "invalid_parameter_identity")
                    continue
                key = (name, location)
                if key in seen:
                    self.issue(at, "duplicate_parameter_identity")
                    continue
                seen.add(key)
                item = {
                    "name": name,
                    "in": location,
                    "pointer": at,
                    "definition_pointer": obj.definition,
                    "required": obj.value.get("required") is True,
                }
                for field in (
                    "style",
                    "explode",
                    "allowReserved",
                    "allowEmptyValue",
                    "deprecated",
                ):
                    if field in obj.value and isinstance(obj.value[field], (str, bool)):
                        item[field] = obj.value[field]
                if "schema" in obj.value:
                    item["schema"] = summarize(self, obj.value["schema"], obj.location("schema"))
                if "content" in obj.value:
                    item["content"] = self.content(obj)
                if location == "path" and not item["required"]:
                    self.issue(at, "path_parameter_must_be_required")
                result[key] = item
        return list(result.values())

    def content(self, obj):
        result = []
        for name, media in self.mapping(obj.value.get("content", {}), obj.location("content")):
            at = pointer(obj.location("content"), name)
            if not isinstance(media, dict):
                self.issue(at, "invalid_media_type_object")
                continue
            row = {"media_type": name, "pointer": at}
            if "schema" in media:
                row["schema"] = summarize(self, media["schema"], pointer(at, "schema"))
            if "encoding" in media:
                row["encoding_pointer"] = pointer(at, "encoding")
            result.append(row)
            if len(result) >= 32:
                self.issue(obj.location("content"), "media_summary_limit")
                break
        return result

    def headers(self, obj):
        result = []
        for name, value in self.mapping(obj.value.get("headers", {}), obj.location("headers")):
            at = pointer(obj.location("headers"), name)
            header = self.object(value, at)
            if header is None:
                continue
            row = {"name": name, "pointer": at, "definition_pointer": header.definition}
            if "schema" in header.value:
                row["schema"] = summarize(self, header.value["schema"], header.location("schema"))
            if "content" in header.value:
                row["content"] = self.content(header)
            result.append(row)
            if len(result) >= 128:
                self.issue(obj.location("headers"), "header_summary_limit")
                break
        return result

    def servers(self, path_item, operation, address):
        selected = self.document.get("servers", [{"url": "/"}])
        source, explicit = "/servers", False
        if selected == []:
            selected = [{"url": "/"}]
        for obj in (path_item, operation):
            if "servers" in obj.value:
                selected, source, explicit = (
                    obj.value["servers"],
                    obj.location("servers"),
                    True,
                )
        if not isinstance(selected, list):
            self.issue(source, "expected_server_array")
            return []
        if explicit and not selected:
            self.issue(source, "empty_override_server_array")
        result = []
        for index, server in enumerate(selected[:32]):
            at = pointer(source, index)
            if (
                not isinstance(server, dict)
                or not isinstance(server.get("url"), str)
                or len(server["url"]) > 8000
            ):
                self.issue(at, "invalid_server")
                continue
            template = server["url"]
            variables, substitutions = [], {}
            for name, variable in self.mapping(server.get("variables", {}), pointer(at, "variables")):
                if not isinstance(variable, dict):
                    self.issue(at, "invalid_server_variable")
                    continue
                default = variable.get("default")
                item = {
                    "name": name,
                    "pointer": pointer(pointer(at, "variables"), name),
                }
                if isinstance(default, str) and len(default) <= 4000:
                    item["default"] = default
                    enum = variable.get("enum")
                    if enum is not None and (not isinstance(enum, list) or default not in enum):
                        self.issue(item["pointer"], "server_default_not_in_enum")
                    else:
                        substitutions[name] = default
                else:
                    self.issue(item["pointer"], "missing_string_server_default")
                if "enum" in variable:
                    item["enum_pointer"] = pointer(item["pointer"], "enum")
                variables.append(item)
                if len(variables) >= 128:
                    self.issue(at, "server_variable_limit")
                    break
            expanded = re.sub(
                r"\{([^{}]+)\}", lambda m, values=substitutions: values.get(m[1], m[0]), template
            )
            try:
                base = urljoin(self.source_url, expanded)
                if urlsplit(base).query or urlsplit(base).fragment:
                    raise ValueError("Server query/fragment concatenation is not supported")
                url = base.rstrip("/") + "/" + address.lstrip("/")
                url = normalize_url(url)
            except ValueError:
                self.issue(at, "unsupported_server_url")
                url = ""
            result.append(
                {
                    "pointer": at,
                    "url_template": template,
                    "variables": variables,
                    "resolved_url": url,
                    "unresolved": not url or "{" in url or "}" in url,
                }
            )
        if len(selected) > 32:
            self.issue(source, "server_summary_limit")
        return result

    def security(self, operation):
        values = operation.value.get("security", self.document.get("security", []))
        at = operation.location("security") if "security" in operation.value else "/security"
        if not isinstance(values, list):
            self.issue(at, "invalid_security_requirements")
            return []
        result = []
        for index, option in enumerate(values[:64]):
            where = pointer(at, index)
            names = []
            for name, scopes in self.mapping(option, where):
                if not isinstance(scopes, list) or any(not isinstance(s, str) for s in scopes):
                    self.issue(where, "invalid_security_scopes")
                    continue
                names.append(
                    {
                        "name": name,
                        "scopes": scopes[:64],
                        "definition_pointer": pointer("/components/securitySchemes", name),
                    }
                )
            result.append({"pointer": where, "schemes": names})
        if len(values) > 64:
            self.issue(at, "security_summary_limit")
        return result

    def path_item(self, value, at, address, role="http", trigger="", depth=0, definition_at=None):
        if self.full():
            return
        obj = self.object(value, definition_at or at, kind="path_item")
        kind = "webhook" if role == "webhook" else "path"
        parent = self.add(
            kind,
            at,
            obj.definition if obj else at,
            address=address,
            role=role,
            unresolved=obj is None,
        )
        if obj is None or not parent:
            return
        if trigger:
            self.link(trigger, parent, "declares_callback_path")
        for method in METHODS:
            if method not in obj.value:
                continue
            if self.full():
                break
            self.operation(obj, method, pointer(at, method), address, role, parent, depth)

    def operation(self, path_item, method, at, address, role, parent, depth):
        if self.operation_count >= self.max_operations:
            self.operations_omitted += 1
            self.issue(at, "operation_limit")
            return
        value = path_item.value[method]
        if isinstance(value, dict) and "$ref" in value:
            self.issue(path_item.location(method), "operation_reference_not_supported")
            return
        obj = self.object(value, path_item.location(method))
        if obj is None:
            return
        parameters = self.parameters(path_item, obj)
        servers = self.servers(path_item, obj, address) if role == "http" else []
        candidates = []
        for server in servers:
            if not server["resolved_url"]:
                continue
            url = server["resolved_url"]
            required = [p for p in parameters if p["required"]]
            query = [(p["name"], "{" + p["name"] + "}") for p in required if p["in"] == "query"]
            if query:
                url += ("&" if "?" in url else "?") + urlencode(query, safe="{}")
            candidates.append(
                {
                    "url": url,
                    "method": method.upper(),
                    "unresolved": server["unresolved"] or bool(required),
                    "required_parameters": [{"name": p["name"], "in": p["in"]} for p in required],
                }
            )
        details = {
            "role": role,
            "method": method.upper(),
            "address": address,
            "application_direction": "client_to_provider" if role == "http" else "provider_to_consumer",
            "parameters": parameters,
            "servers": servers,
            "callable_candidates": candidates,
            "security": self.security(obj),
            **self.metadata(obj),
        }
        if "requestBody" in obj.value:
            body = self.object(obj.value["requestBody"], obj.location("requestBody"))
            if body is not None:
                details["request_body"] = {
                    "pointer": obj.location("requestBody"),
                    "definition_pointer": body.definition,
                    "required": body.value.get("required") is True,
                    "content": self.content(body),
                }
        key = self.add("operation", at, obj.definition, **details)
        if not key:
            return
        self.operation_count += 1
        self.link(parent, key, "declares_operation")
        for name, callback in self.mapping(obj.value.get("callbacks", {}), obj.location("callbacks")):
            if self.full():
                break
            source = pointer(obj.location("callbacks"), name)
            found = self.object(callback, source)
            occurrence = pointer(pointer(at, "callbacks"), name)
            callback_key = self.add(
                "callback",
                occurrence,
                found.definition if found else source,
                name=name,
                unresolved=found is None,
            )
            self.link(key, callback_key, "declares_callback")
            if found is None:
                continue
            if depth >= 4:
                self.issue(source, "callback_depth_limit")
                continue
            for expression, path in self.mapping(found.value, found.definition):
                if expression.startswith("x-"):
                    continue
                self.path_item(
                    path,
                    pointer(occurrence, expression),
                    expression,
                    "callback",
                    callback_key,
                    depth + 1,
                    definition_at=found.location(expression),
                )
        for status, response in self.mapping(obj.value.get("responses", {}), obj.location("responses")):
            if self.full():
                break
            source = pointer(obj.location("responses"), status)
            found = self.object(response, source)
            occurrence = pointer(pointer(at, "responses"), status)
            response_key = self.add(
                "response",
                occurrence,
                found.definition if found else source,
                status_code=status,
                unresolved=found is None,
                content=self.content(found) if found else [],
                headers=self.headers(found) if found else [],
            )
            self.link(key, response_key, "declares_response")
            if found is None:
                continue
            for name, value in self.mapping(found.value.get("links", {}), found.location("links")):
                if self.full():
                    break
                link_source = pointer(found.location("links"), name)
                link_obj = self.object(value, link_source)
                link_at = pointer(pointer(occurrence, "links"), name)
                link_key = self.add(
                    "response_link",
                    link_at,
                    link_obj.definition if link_obj else link_source,
                    name=name,
                    source_operation=at,
                    unresolved=True,
                )
                self.link(response_key, link_key, "declares_link")
                if link_key and link_obj:
                    self.links.append((link_key, link_obj))

    def resolve_links(self):
        operations = [e for e in self.entities.values() if e["kind"] == "operation"]
        identifiers = {}
        for operation in operations:
            if operation.get("operationId"):
                identifiers.setdefault(operation["operationId"], []).append(operation)
        for group in identifiers.values():
            if len(group) > 1:
                self.issue(group[0]["pointer"], "duplicate_operation_id")
        for key, obj in self.links:
            if self.entity_capacity_exhausted:
                self.issue(key, "link_resolution_budget")
                break
            value, matches = obj.value, []
            if ("operationRef" in value) == ("operationId" in value):
                self.issue(obj.definition, "invalid_link_target")
            elif "operationId" in value:
                matches = [e for e in operations if e.get("operationId") == value["operationId"]]
            else:
                target = self.target(value["operationRef"], obj.location("operationRef"))
                if target is not None:
                    _, location = target
                    matches = [e for e in operations if location in {e["pointer"], e["definition_pointer"]}]
            details = {}
            details["unresolved"] = len(matches) != 1
            details["target_operation"] = matches[0]["pointer"] if len(matches) == 1 else None
            if len(matches) != 1:
                self.issue(obj.definition, "missing_or_ambiguous_link_target")
            details["parameter_bindings"] = []
            for name, mapping in self.mapping(value.get("parameters", {}), obj.location("parameters")):
                binding = {"parameter": name, "value_pointer": pointer(obj.location("parameters"), name)}
                if len(json.dumps(mapping, ensure_ascii=False).encode()) <= 8192:
                    binding["value"] = mapping
                else:
                    binding["value_retained"] = False
                    self.issue(binding["value_pointer"], "link_binding_value_limit")
                details["parameter_bindings"].append(binding)
                if len(details["parameter_bindings"]) >= 128:
                    self.issue(obj.definition, "link_parameter_limit")
                    break
            for field in ("requestBody", "server"):
                if field in value:
                    details[field + "_pointer"] = obj.location(field)
            if self.update(key, details) and len(matches) == 1:
                self.link(key, matches[0]["pointer"], "links_to_operation")

    def run(self):
        for name, value in self.mapping(self.document.get("paths", {}), "/paths"):
            if self.full():
                break
            if not name.startswith("/") or "?" in name or "#" in name:
                self.issue(pointer("/paths", name), "invalid_path_template")
                continue
            self.path_item(value, pointer("/paths", name), name)
        for name, value in self.mapping(self.document.get("webhooks", {}), "/webhooks"):
            if self.full():
                break
            if not self.v31:
                self.issue(pointer("/webhooks", name), "webhooks_not_supported_by_openapi30")
                continue
            self.path_item(value, pointer("/webhooks", name), name, "webhook")
        self.resolve_links()
        components = self.document.get("components", {})
        if isinstance(components, dict):
            for name, value in self.mapping(components.get("schemas", {}), "/components/schemas"):
                if self.full():
                    break
                at = pointer("/components/schemas", name)
                self.add("schema", at, at, schema=summarize(self, value, at))
        else:
            self.issue("/components", "expected_mapping")
        return self


def build(
    text,
    syntax,
    source_url,
    max_operations,
    *,
    response_sha256="",
    source_identity_sha256="",
    max_entities=2000,
):
    source_identity_sha256 = source_identity_sha256 or sha(source_url)
    text_hash = sha(text)
    retained = len(text.encode("utf-8")) <= MAX_BYTES
    base = dict(
        id=sha(
            json.dumps(
                [
                    "openapi",
                    1,
                    source_identity_sha256,
                    text_hash,
                    max_operations,
                    max_entities,
                ],
                separators=(",", ":"),
            )
        ),
        source_url=safe_url(source_url),
        source_identity_sha256=source_identity_sha256,
        response_sha256=response_sha256,
        text_sha256=text_hash,
        source_base64=base64.b64encode(text.encode()).decode("ascii") if retained else "",
        text_retained=retained,
        syntax=syntax,
        max_operations=max_operations,
        max_entities=max_entities,
        status="invalid",
    )
    try:
        document = read(text, syntax)
        if not is_openapi(document):
            raise DocumentError("Not an OpenAPI declaration")
    except DocumentError as exc:
        return ContractSnapshot(**base, issues=[{"pointer": "", "reason": str(exc)}]).model_dump()
    version = str(document.get("openapi", ""))[:100]
    title = (
        str(document.get("info", {}).get("title", ""))[:300] if isinstance(document.get("info"), dict) else ""
    )
    if not re.fullmatch(r"3\.[01]\.[0-9]+", version):
        return ContractSnapshot(
            **{**base, "status": "unsupported"},
            version=version,
            title=title,
            issues=[{"pointer": "/openapi", "reason": "unsupported_openapi_version"}],
        ).model_dump()
    parser = OpenAPIParser(document, source_url, max_operations, max_entities).run()
    return ContractSnapshot.from_parser(base, document, parser, version, title).model_dump()
