"""Private, bounded exchange evidence for joining responses to later OpenAPI documents."""

import hashlib
import json
import os
from pathlib import Path

from .artifacts import atomic_write
from .batch import no_symlink
from .openapi_expressions import Exchange, MISSING, json_text, read_json, sensitive_url
from .request_templates import DEFAULT_REQUESTS, encode
from .urls import SECRET, normalize_url

MAX_RECORD_BYTES = 4_200_000
FIELDS = {
    "codec",
    "url",
    "method",
    "status",
    "depth",
    "ingress",
    "source_sha256",
    "headers",
    "bodies",
    "exclusions",
    "body_representation",
}


def project(value, excluded, pointer=""):
    if isinstance(value, dict):
        output = {}
        for key, item in value.items():
            path = pointer + "/" + key.replace("~", "~0").replace("/", "~1")
            if SECRET.search(key):
                excluded.append(path)
            else:
                output[key] = project(item, excluded, path)
        return output
    if isinstance(value, list):
        return [project(item, excluded, pointer + "/" + str(i)) for i, item in enumerate(value)]
    if sensitive_url(value):
        excluded.append(pointer)
        return None
    return value


def header_pairs(headers):
    if headers is None:
        return []
    if hasattr(headers, "multi_items"):
        pairs = list(headers.multi_items())
    elif isinstance(headers, dict):
        pairs = list(headers.items())
    else:
        pairs = list(headers)
    if len(pairs) > 128:
        raise ValueError("exchange_header_count_limit")
    output = []
    for key, value in pairs:
        if (
            not isinstance(key, str)
            or not isinstance(value, str)
            or len(key) > 256
            or len(value.encode()) > 8000
        ):
            raise ValueError("exchange_header_value_limit")
        if not SECRET.search(key) and not sensitive_url(value):
            output.append([key.lower(), value])
    return output


def record(
    url,
    method,
    status,
    body,
    *,
    request_body="",
    request_headers=None,
    response_headers=None,
    depth=0,
    ingress="http",
):
    url = normalize_url(url)
    if sensitive_url(url):
        raise ValueError("credential_url_requires_scoped_binding")
    if method.upper() not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"}:
        raise ValueError("invalid_exchange_method")
    if type(status) is not int or not 100 <= status <= 599 or type(depth) is not int or not 0 <= depth <= 13:
        raise ValueError("invalid_exchange_status_or_depth")
    if ingress not in {"http", "browser", "har"}:
        raise ValueError("invalid_exchange_ingress")
    bodies, exclusions = {}, {}
    for side, text in (("request", request_body), ("response", body)):
        if not text:
            continue
        parsed = read_json(text)
        if parsed.found:
            excluded = []
            bodies[side] = json_text(project(parsed.value, excluded))
            if excluded:
                exclusions[side] = excluded
    return {
        "codec": 1,
        "body_representation": "decoded_response_text_utf8",
        "url": url,
        "method": method.upper(),
        "status": status,
        "depth": depth,
        "ingress": ingress,
        "source_sha256": hashlib.sha256(body.encode()).hexdigest(),
        "headers": {"request": header_pairs(request_headers), "response": header_pairs(response_headers)},
        "bodies": bodies,
        "exclusions": exclusions,
    }


def path_for(reference, directory):
    if len(reference) != 64 or any(c not in "0123456789abcdef" for c in reference):
        raise ValueError("invalid_exchange_reference")
    directory = Path(directory or DEFAULT_REQUESTS) / "openapi-exchanges"
    no_symlink(directory)
    return directory / (reference + ".json")


def save(value, directory=None):
    raw = encode(value).encode()
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("exchange_record_byte_limit")
    reference = hashlib.sha256(raw).hexdigest()
    path = path_for(reference, directory)
    no_symlink(path)
    if path.exists():
        load(reference, directory)
    else:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_write(path, raw.decode())
    return reference, len(raw)


def load(reference, directory=None):
    path = path_for(reference, directory)
    no_symlink(path)
    if not path.is_file() or path.stat().st_size > MAX_RECORD_BYTES:
        raise ValueError("exchange_evidence_missing_or_oversized")
    if os.name != "nt" and path.stat().st_mode & 0o077:
        raise ValueError("exchange_evidence_requires_private_permissions")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != reference:
        raise ValueError("exchange_evidence_integrity_failed")
    value = json.loads(raw)
    if (
        set(value) != FIELDS
        or value["codec"] != 1
        or value["body_representation"] != "decoded_response_text_utf8"
        or encode(value).encode() != raw
    ):
        raise ValueError("invalid_exchange_evidence")
    # Reconstruct the sanitized projection, including its original numeric spelling.
    rebuilt = record(
        value["url"],
        value["method"],
        value["status"],
        value["bodies"].get("response", ""),
        request_body=value["bodies"].get("request", ""),
        request_headers=value["headers"]["request"],
        response_headers=value["headers"]["response"],
        depth=value["depth"],
        ingress=value["ingress"],
    )
    if (
        rebuilt["bodies"] != value["bodies"]
        or rebuilt["headers"] != value["headers"]
        or rebuilt["exclusions"]
    ):
        raise ValueError("exchange_evidence_projection_changed")
    if len(value["source_sha256"]) != 64 or any(c not in "0123456789abcdef" for c in value["source_sha256"]):
        raise ValueError("invalid_exchange_source_hash")
    if any(
        side not in {"request", "response"}
        or not isinstance(paths, list)
        or len(paths) > 100_000
        or any(not isinstance(p, str) or (p and not p.startswith("/")) for p in paths)
        for side, paths in value["exclusions"].items()
    ):
        raise ValueError("invalid_exchange_exclusions")
    return value


def exchange(value):
    bodies = {side: read_json(text) for side, text in value["bodies"].items()}
    if any(not result.found for result in bodies.values()):
        raise ValueError("invalid_exchange_body")
    return Exchange(
        value["url"],
        value["method"],
        value["status"],
        request_body=bodies["request"].value if "request" in bodies else MISSING,
        response_body=bodies["response"].value if "response" in bodies else MISSING,
        request_headers=value["headers"]["request"],
        response_headers=value["headers"]["response"],
        body_exclusions=value["exclusions"],
    )


def summary(value):
    from .urls import safe_url

    result = {key: value[key] for key in ("url", "method", "status", "depth", "ingress", "source_sha256")}
    result["url"] = safe_url(result["url"])
    return result
