"""Associate observed exchanges with declared operations and select response Links."""

from dataclasses import dataclass
import re
from urllib.parse import quote, unquote, urlsplit

from .openapi_expressions import Value
from .urls import normalize_url

UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")


def canonical_path(path):
    if len(path) > 8000 or re.search(r"%(?![0-9A-Fa-f]{2})", path):
        raise ValueError("invalid_or_oversized_path")
    encoded = quote(path, safe="/%:@!$&'()*+,;=-._~{}", encoding="utf-8", errors="strict")
    normalized = re.sub(
        r"%([0-9A-Fa-f]{2})",
        lambda m: chr(int(m[1], 16)) if chr(int(m[1], 16)) in UNRESERVED else "%" + m[1].upper(),
        encoded,
    )
    if len(normalized) > 8000:
        raise ValueError("encoded_path_limit")
    return normalized


@dataclass(frozen=True)
class Match:
    contract: dict
    operation: dict
    path_values: dict[str, str]
    concrete: bool


def resolved_server_url(operation, server):
    url, address = server.get("resolved_url", ""), operation.get("address", "")
    if not url or not address or not url.endswith(address):
        return ""
    # A remaining server variable cannot be supplied by a coincidentally named path argument.
    base = url[: -len(address)]
    return "" if "{" in base or "}" in base else url


def match_template(template, observed_url):
    """Compare origins exactly; only path-template values may vary."""
    try:
        declared = urlsplit(normalize_url(template))
        actual = urlsplit(normalize_url(observed_url))
        if declared.scheme != actual.scheme or declared.netloc != actual.netloc:
            return Value.missing("origin_does_not_match")
        if declared.query or declared.fragment:
            return Value.missing("unsupported_server_query_or_fragment")
        wanted, observed = canonical_path(declared.path), canonical_path(actual.path)
        if any(len(re.findall(r"\{[^{}\/]+\}", segment)) > 1 for segment in wanted.split("/")):
            return Value.missing("ambiguous_path_parameter_segment")
        parts, names, cursor = [], [], 0
        for token in re.finditer(r"\{([^{}\/]+)\}", wanted):
            prefix = wanted[cursor : token.start()]
            if "{" in prefix or "}" in prefix:
                return Value.missing("invalid_path_template")
            parts.append(re.escape(prefix))
            name = token[1]
            if name in names:
                parts.append("(?P=v" + str(names.index(name)) + ")")
            else:
                if len(names) >= 64:
                    return Value.missing("path_template_limit")
                names.append(name)
                parts.append("(?P<v" + str(len(names) - 1) + ">[^/]+)")
            cursor = token.end()
        tail = wanted[cursor:]
        if "{" in tail or "}" in tail:
            return Value.missing("invalid_path_template")
        parts.append(re.escape(tail))
        found = re.fullmatch("".join(parts), observed)
        if found is None:
            return Value.missing("path_does_not_match")
        values = {
            name: unquote(found.group("v" + str(index)), encoding="utf-8", errors="strict")
            for index, name in enumerate(names)
        }
        return Value(True, values)
    except (ValueError, UnicodeError):
        return Value.missing("invalid_observed_or_declared_url")


def match_exchange(contracts, exchange):
    candidates, visited, seen = [], 0, set()
    for contract in contracts:
        for operation in contract["entities"]:
            if (
                operation["kind"] != "operation"
                or operation.get("role") != "http"
                or operation.get("method") != exchange.method.upper()
            ):
                continue
            for server in operation.get("servers", []):
                visited += 1
                if visited > 20_000:
                    return Value.missing("operation_match_budget")
                template = resolved_server_url(operation, server)
                if not template:
                    continue
                matched = match_template(template, exchange.url)
                if matched.found:
                    candidate = Match(contract, operation, matched.value, not matched.value)
                    identity = (contract["id"], operation["pointer"], tuple(sorted(matched.value.items())))
                    if identity not in seen:
                        seen.add(identity)
                        candidates.append(candidate)
    # Concrete-path precedence applies inside one description; a second matching
    # description is independent evidence and cannot be discarded by that rule.
    groups = {}
    for candidate in candidates:
        groups.setdefault(candidate.contract["id"], []).append(candidate)
    candidates = [
        candidate for group in groups.values() for candidate in ([c for c in group if c.concrete] or group)
    ]
    if len(candidates) != 1:
        return Value.missing("operation_match_missing" if not candidates else "ambiguous_operation_match")
    return Value(True, candidates[0])


def response_links(match, status):
    """An exact response definition wins over its range or default, even with no Links."""
    entities = {entity["pointer"]: entity for entity in match.contract["entities"]}
    responses = [
        entities[r["target"]]
        for r in match.contract["relations"]
        if r["source"] == match.operation["pointer"] and r["relation"] == "declares_response"
    ]
    selected = []
    for code in (str(status), str(status)[0] + "XX", "default"):
        selected = [response for response in responses if response.get("status_code") == code]
        if selected:
            break
    if len(selected) != 1:
        return Value.missing(
            "response_definition_missing" if not selected else "ambiguous_response_definition"
        )
    response = selected[0]
    if response.get("unresolved"):
        return Value.missing("response_definition_unresolved")
    return Value(
        True,
        [
            entities[r["target"]]
            for r in match.contract["relations"]
            if r["source"] == response["pointer"] and r["relation"] == "declares_link"
        ],
    )
