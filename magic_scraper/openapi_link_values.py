"""Bind an observed response Link to concrete GET URLs without guessing parameters."""

from dataclasses import replace
import re
from urllib.parse import quote, urlencode, urljoin, urlsplit, urlunsplit

import yaml

from .api_documents import DocumentError, DocumentLoader, read
from .jsonl_reader import Number
from .openapi_contracts import source_text
from .openapi_expressions import JSON_NUMBER, Value, evaluate, pointer_value, read_json, sensitive_value
from .openapi_runtime import response_links, resolved_server_url
from .openapi_refs import OpenAPIResolver
from .urls import SECRET, normalize_url


class ExactLoader(DocumentLoader):
    yaml_constructors = dict(DocumentLoader.yaml_constructors)


def yaml_number(loader, node):
    value = loader.construct_scalar(node)
    if not JSON_NUMBER.fullmatch(value):
        raise DocumentError("unsupported_yaml_numeric_lexeme")
    return Number(value)


for tag in ("int", "float"):
    ExactLoader.add_constructor("tag:yaml.org,2002:" + tag, yaml_number)


def retained_document(contract):
    text = source_text(contract)
    if contract["syntax"] == "json":
        return read_json(text)
    try:
        # Retain the a54 reader's validation rules; only numeric representation differs.
        read(text, "yaml")
        return Value(True, yaml.load(text, Loader=ExactLoader))
    except (DocumentError, yaml.YAMLError):
        return Value.missing("unsupported_exact_yaml_document")


def parameter_identity(parameters, binding):
    def matches(name, location=None):
        return [
            p
            for p in parameters
            if (location is None or p["in"] == location)
            and (p["name"].lower() == name.lower() if p["in"] == "header" else p["name"] == name)
        ]

    location, sep, name = binding.partition(".")
    selected = matches(name, location) if sep and location in {"path", "query", "header", "cookie"} else []
    selected = selected or matches(binding)
    if len(selected) != 1:
        return Value.missing("unknown_link_parameter" if not selected else "ambiguous_link_parameter")
    return Value(True, selected[0])


def complete_request_contract(contract, operation, document):
    """An index may omit unresolved parameters; omitted requirements cannot be guessed away."""
    parent_pointer = operation["pointer"].rsplit("/", 1)[0]
    raw_parent = pointer_value(document, parent_pointer)
    if not raw_parent.found:
        return False
    resolver = OpenAPIResolver(document, contract["source_url"])
    parent = resolver.object(raw_parent.value, parent_pointer, kind="path_item")
    if parent is None:
        return False
    method = operation["method"].lower()
    raw_operation = resolver.object(parent.value.get(method), parent.location(method))
    if raw_operation is None:
        return False
    identities = set()
    for owner in (parent, raw_operation):
        parameters = owner.value.get("parameters", [])
        if not isinstance(parameters, list) or len(parameters) > 128:
            return False
        seen = set()
        for index, value in enumerate(parameters):
            parameter = resolver.object(value, owner.location("parameters") + "/" + str(index))
            if parameter is None:
                return False
            value = parameter.value
            name, location = value.get("name"), value.get("in")
            if (
                type(name) is not str
                or not name
                or type(location) is not str
                or location not in {"path", "query", "header", "cookie"}
                or ("required" in value and type(value["required"]) is not bool)
            ):
                return False
            key = (location, name.lower() if location == "header" else name)
            if key in seen:
                return False
            seen.add(key)
            identities.add(key)
    indexed = {
        (p["in"], p["name"].lower() if p["in"] == "header" else p["name"])
        for p in operation.get("parameters", [])
    }
    if indexed != identities:
        return False
    if "requestBody" in raw_operation.value:
        body = resolver.object(raw_operation.value["requestBody"], raw_operation.location("requestBody"))
        if body is None or ("required" in body.value and type(body.value["required"]) is not bool):
            return False
    return True


def scalar_text(value):
    if isinstance(value, Number):
        return Value(True, str(value)) if len(value) <= 8000 else Value.missing("parameter_value_limit")
    if type(value) is str:
        try:
            if len(value.encode("utf-8")) > 8000:
                return Value.missing("parameter_value_limit")
        except UnicodeError:
            return Value.missing("invalid_parameter_unicode")
        return Value(True, value)
    if type(value) is bool:
        return Value(True, "true" if value else "false")
    if type(value) is int:
        return Value(True, str(value))
    return Value.missing("unsupported_parameter_value_type")


def target_templates(contract, target, link):
    if "server" not in link:
        servers = target.get("servers", [])
        urls = [url for s in servers if (url := resolved_server_url(target, s))]
        issues = ["target_server_unresolved"] if len(urls) != len(servers) else []
        return (
            Value(True, {"templates": urls, "issues": issues})
            if urls
            else Value.missing("target_server_unresolved")
        )
    server = link["server"]
    if not isinstance(server, dict) or type(server.get("url")) is not str:
        return Value.missing("invalid_link_server")
    template = server["url"]
    if len(template) > 8000:
        return Value.missing("link_server_limit")
    variables = server.get("variables", {})
    if not isinstance(variables, dict):
        return Value.missing("invalid_link_server_variables")
    values = {}
    for name in re.findall(r"\{([^{}]+)\}", template):
        variable = variables.get(name)
        if not isinstance(variable, dict) or type(variable.get("default")) is not str:
            return Value.missing("link_server_variable_unresolved")
        value = variable["default"]
        if len(value) > 4000 or (
            "enum" in variable and (not isinstance(variable["enum"], list) or value not in variable["enum"])
        ):
            return Value.missing("link_server_variable_unresolved")
        values[name] = value
    expanded = re.sub(r"\{([^{}]+)\}", lambda m: values[m[1]], template)
    if "{" in expanded or "}" in expanded:
        return Value.missing("link_server_variable_unresolved")
    try:
        base = normalize_url(urljoin(contract["source_url"], expanded))
        if urlsplit(base).query or urlsplit(base).fragment:
            return Value.missing("unsupported_link_server_query_or_fragment")
        url = base.rstrip("/") + "/" + target["address"].lstrip("/")
        return Value(True, {"templates": [normalize_url(url)], "issues": []})
    except ValueError:
        return Value.missing("invalid_link_server_url")


def bind_link(match, link, exchange):
    applicable = response_links(match, exchange.status)
    if not applicable.found or link not in applicable.value:
        return Value.missing("link_does_not_apply_to_observed_response")
    if link.get("unresolved") or not link.get("target_operation"):
        return Value.missing("link_target_unresolved")
    target = next((e for e in match.contract["entities"] if e["pointer"] == link["target_operation"]), None)
    if not target or target.get("role") != "http" or target.get("method") != "GET":
        return Value.missing("target_is_not_an_ordinary_get")
    raw = retained_document(match.contract)
    if not raw.found:
        return raw
    if not complete_request_contract(match.contract, target, raw.value):
        return Value.missing("target_request_contract_incomplete")
    if not complete_request_contract(match.contract, match.operation, raw.value):
        return Value.missing("source_request_contract_incomplete")
    found = pointer_value(raw.value, link["definition_pointer"])
    if not found.found or not isinstance(found.value, dict):
        return Value.missing("link_source_unavailable")
    definition = found.value
    if "requestBody" in definition or target.get("request_body", {}).get("required"):
        return Value.missing("get_request_body_binding_not_supported")
    parameters = target.get("parameters", [])
    source = replace(
        exchange, path_values=match.path_values, parameters=match.operation.get("parameters", [])
    )
    bindings, omitted, seen = {}, [], set()
    raw_bindings = definition.get("parameters", {})
    if not isinstance(raw_bindings, dict) or len(raw_bindings) > 128:
        return Value.missing("invalid_or_oversized_link_bindings")
    for name, expression in raw_bindings.items():
        identity = parameter_identity(parameters, name)
        if not identity.found:
            return identity
        parameter = identity.value
        key = (parameter["in"], parameter["name"])
        if key in seen:
            return Value.missing("duplicate_link_parameter_binding")
        seen.add(key)
        if SECRET.search(parameter["name"]):
            return Value.missing("credential_parameter_requires_scoped_binding")
        result = evaluate(expression, source)
        if not result.found:
            if parameter.get("required") or parameter["in"] == "path":
                return Value.missing("required_link_value_unresolved:" + result.reason)
            omitted.append({"in": parameter["in"], "name": parameter["name"], "reason": result.reason})
            continue
        if parameter["in"] not in {"path", "query"}:
            return Value.missing("non_url_parameter_requires_request_binding")
        if sensitive_value(result.value):
            return Value.missing("credential_value_requires_scoped_binding")
        default_style = "simple" if parameter["in"] == "path" else "form"
        if (
            parameter.get("style", default_style) != default_style
            or "content" in parameter
            or parameter.get("allowReserved")
        ):
            return Value.missing("unsupported_parameter_serialization")
        rendered = scalar_text(result.value)
        if not rendered.found:
            return rendered
        if parameter["in"] == "path" and rendered.value in {"", ".", ".."}:
            return Value.missing("ambiguous_path_parameter_value")
        bindings[key] = rendered.value
    for parameter in parameters:
        if (parameter.get("required") or parameter["in"] == "path") and (
            parameter["in"],
            parameter["name"],
        ) not in bindings:
            return Value.missing("required_target_parameter_missing")
    templates = target_templates(match.contract, target, definition)
    if not templates.found:
        return templates
    urls = []
    for template in templates.value["templates"]:
        try:
            parts = urlsplit(normalize_url(template))
            if "{" in parts.netloc or "}" in parts.netloc or parts.query or parts.fragment:
                return Value.missing("unresolved_target_server")
            missing = False

            def substitute(found):
                nonlocal missing
                key = ("path", found[1])
                if key not in bindings:
                    missing = True
                    return found[0]
                return quote(bindings[key], safe="", encoding="utf-8", errors="strict")

            path = re.sub(r"\{([^{}]+)\}", substitute, parts.path)
            if missing or "{" in path or "}" in path:
                return Value.missing("target_path_parameter_missing")
            query = urlencode(
                [(name, value) for (location, name), value in bindings.items() if location == "query"],
                quote_via=quote,
            )
            url = normalize_url(urlunsplit((parts.scheme, parts.netloc, path, query, "")))
            if len(url.encode("utf-8")) > 8000:
                return Value.missing("resolved_url_limit")
            if url not in urls:
                urls.append(url)
        except (ValueError, UnicodeError):
            return Value.missing("invalid_bound_target_url")
    return Value(
        True,
        {
            "urls": urls,
            "method": "GET",
            "target_operation": target["pointer"],
            "omitted_parameters": omitted,
            "issues": templates.value["issues"],
        },
    )
