"""URL identity, scope, and report redaction. No host guessing or global rewrites."""

from __future__ import annotations

import hashlib
import ipaddress
import re
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit

SECRET = re.compile(
    r"(token|secret|password|passwd|authorization|cookie|api[_-]?key|signature|session|credential|^sig$|^key$)",
    re.I,
)


def safe_value(key, value):
    if SECRET.search(str(key)):
        return "[REDACTED]"
    if key in ("query", "$query") and isinstance(value, str) and re.match(r"\s*select\b", value, re.I):
        return "[SoQL document omitted; request signature retained]"
    if (
        key == "query"
        and isinstance(value, str)
        and "{" in value
        and (
            re.search(r"\b(?:query|mutation|subscription|fragment)\b", value)
            or value.lstrip("\ufeff ,\r\n\t").startswith("{")
        )
    ):
        return "[GraphQL document omitted; operation signature retained]"
    return value


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:24]


def normalize_url(value: str, base: str = "") -> str:
    value = value.strip()
    if any(ord(c) < 32 for c in value):
        raise ValueError("URL contains control characters")
    if base:
        value = urljoin(base, value)
    p = urlsplit(value)
    if p.scheme.lower() not in ("http", "https") or not p.hostname:
        raise ValueError("Only absolute HTTP(S) URLs are supported")
    if p.username is not None or p.password is not None:
        raise ValueError("Credentials in URLs are not supported")
    _ = p.port  # Validate port syntax.
    host = p.hostname.encode("idna").decode().lower()
    if ":" in host:
        host = f"[{host}]"
    port = f":{p.port}" if p.port and (p.scheme, p.port) not in [("http", 80), ("https", 443)] else ""
    # Preserve query order, duplicates, encoded paths, and SPA fragments.
    return urlunsplit((p.scheme.lower(), host + port, p.path or "/", p.query, p.fragment))


def fetch_url(url: str) -> str:
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, p.path, p.query, ""))


def origin(url: str) -> str:
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}"


def safe_url(url: str) -> str:
    try:
        p = urlsplit(url)
        query = urlencode([(k, safe_value(k, v)) for k, v in parse_qsl(p.query, keep_blank_values=True)])
        fragment = p.fragment
        if "=" in fragment:
            prefix, sep, params = fragment.partition("?")
            params = params if sep else fragment
            params = urlencode([(k, safe_value(k, v)) for k, v in parse_qsl(params, keep_blank_values=True)])
            fragment = prefix + "?" + params if sep else params
        return urlunsplit((p.scheme, p.netloc.rsplit("@", 1)[-1], p.path, query, fragment))
    except ValueError:
        return "[invalid URL]"


def clean(value):
    if isinstance(value, dict):
        return {str(k): clean(safe_value(k, v)) for k, v in value.items()}
    if isinstance(value, list):
        return [clean(x) for x in value]
    if isinstance(value, str) and value.startswith(("http://", "https://", "ws://", "wss://")):
        return safe_url(value)
    return value


def private_host(host: str) -> bool:
    if host.lower() in ("localhost", "localhost.localdomain") or host.lower().endswith(".localhost"):
        return True
    try:
        return not ipaddress.ip_address(host.strip("[]")).is_global
    except ValueError:
        return False


def resource_identity(url: str) -> dict[str, str]:
    p = urlsplit(url)
    route = unquote(p.path + "/" + p.fragment)
    match = re.search(r"/api/(?:v3/)?views/([a-z0-9]{4}-[a-z0-9]{4})(?:\.|/|$)", route, re.I)
    if match:
        return {"platform": "socrata", "dataset": match[1].lower()}
    match = re.search(r"/views/([^/?#]+)/([^/?#]+)", route, re.I)
    if match:
        return {"platform": "tableau", "workbook": match[1], "view": match[2]}
    match = re.search(r"/(?:resource|d)/([a-z0-9]{4}-[a-z0-9]{4})(?:\.|/|$)", route, re.I)
    if match:
        return {"platform": "socrata", "dataset": match[1]}
    query = dict(parse_qsl(p.query))
    if re.fullmatch(r"[a-fA-F0-9]{32}", query.get("id", "")):
        return {"platform": "arcgis", "item": query["id"].lower()}
    return {}


def field_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())
