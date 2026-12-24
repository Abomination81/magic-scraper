"""Separate ArcGIS read parameters from rotating credentials before persistence/replay."""

import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .arcgis_spec import is_layer

AUTH_PARAMS = {"token", "apikey"}


def form_body(value):
    if isinstance(value, str):
        if len(value.encode()) > 200_000 or re.search(r"%(?![a-fA-F0-9]{2})", value):
            raise ValueError("Invalid ArcGIS form encoding")
        try:
            pairs = parse_qsl(value, keep_blank_values=True, strict_parsing=True, errors="strict")
        except (ValueError, UnicodeError):
            raise ValueError("Invalid ArcGIS form encoding") from None
    elif isinstance(value, dict):
        pairs = list(value.items())
    else:
        raise ValueError("ArcGIS form must be an object or encoded form")
    result = {}
    names = set()
    for key, value in pairs:
        if not isinstance(key, str) or not isinstance(value, str) or key.lower() in names:
            raise ValueError("ArcGIS form needs unique string parameters")
        names.add(key.lower())
        result[key] = value
    if len(json.dumps(result).encode()) > 200_000:
        raise ValueError("ArcGIS form exceeds 200 KB")
    return result


def encoding_for(url, method, body, headers=None):
    if method != "POST" or not is_layer(url):
        return "json"
    content_type = next((v for k, v in (headers or {}).items() if k.lower() == "content-type"), "")
    if content_type.split(";", 1)[0].strip().lower() == "application/x-www-form-urlencoded":
        return "form"
    if content_type:
        return "json"
    # Browser gates receive post_data before headers; JSON and form stay distinct.
    if isinstance(body, str) and body and not body.lstrip().startswith(("{", "[")) and "=" in body:
        return "form"
    return "json"


def separate(url, method="GET", body=None, encoding=None):
    """Return a secret-free operation and explicit private parameter placements."""
    encoding = encoding or encoding_for(url, method, body)
    if not is_layer(url):
        if encoding == "form":
            raise ValueError("Form replay requires a recognized ArcGIS read endpoint")
        return url, body, [], encoding
    parts = urlsplit(url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    material = []
    seen = set()
    for key, value in pairs:
        if key.lower() in AUTH_PARAMS:
            if key.lower() in seen:
                raise ValueError("Duplicate ArcGIS credential parameter")
            seen.add(key.lower())
            material.append({"location": "query", "name": key, "value": value})
    if material:
        url = urlunsplit(
            parts._replace(query=urlencode([(k, v) for k, v in pairs if k.lower() not in AUTH_PARAMS]))
        )
    if encoding == "form":
        if method != "POST":
            raise ValueError("Form replay requires POST")
        body = form_body(body)
        for key, value in body.items():
            if key.lower() in AUTH_PARAMS:
                if key.lower() in seen:
                    raise ValueError("Ambiguous ArcGIS credential placement")
                seen.add(key.lower())
                material.append({"location": "form", "name": key, "value": value})
        body = {k: v for k, v in body.items() if k.lower() not in AUTH_PARAMS}
    if any(len(p["value"]) > 16384 or re.search(r"[\r\n\x00]", p["value"]) for p in material):
        raise ValueError("Invalid ArcGIS credential parameter")
    return url, body, material, encoding


def apply(url, method, body, encoding, parameters):
    """Apply only a validated exact operation/native contract's private material."""
    if not parameters:
        return url, body
    url, body, _, _ = separate(url, method, body, encoding)
    parts = urlsplit(url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    for item in parameters:
        if item["location"] == "query":
            pairs.append((item["name"], item["value"]))
        elif method == "POST" and encoding == "form":
            body = {**body, item["name"]: item["value"]}
        else:
            raise ValueError("ArcGIS credential placement differs from its observed operation")
    return urlunsplit(parts._replace(query=urlencode(pairs))), body
