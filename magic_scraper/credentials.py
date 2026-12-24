"""Private request-scoped header bindings; public artifacts contain only opaque references."""

import hashlib
import json
import re
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .urls import fetch_url, normalize_url

AUTH_HEADERS = {
    "authorization",
    "x-api-key",
    "x-csrf-token",
    "x-xsrf-token",
    "x-app-token",
    "x-esri-authorization",
}
MAX_BINDINGS = 2000


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def request_context(url, method="GET", body=None, body_encoding=None, *, separate_parameters=True):
    from .arcgis_credentials import separate

    url = fetch_url(normalize_url(url))
    if separate_parameters:
        url, body, _, encoding = separate(url, method, body, body_encoding)
    else:
        encoding = body_encoding or "json"
    if isinstance(body, str):
        try:
            body = json.loads(body) if body else None
        except ValueError:
            pass
    if method == "GET":
        p = urlsplit(url)
        pairs = parse_qsl(p.query, keep_blank_values=True)
        paging = [
            (k, v)
            for k, v in pairs
            if k in {"$offset", "offset", "skip", "page", "_page", "pageNumber"}
            and re.fullmatch(r"\d{1,18}", v)
        ]
        # Ambiguous parameters and unknown cursors keep their exact request identity.
        if len(paging) == 1:
            name = paging[0][0]
            start = "0" if name in {"$offset", "offset", "skip"} else "1"
            pairs = [(k, start if k == name else v) for k, v in pairs]
        # Repeated query parameters may be order-sensitive (for example first/last value wins).
        if len({k for k, _ in pairs}) == len(pairs):
            pairs = sorted(pairs)
        url = urlunsplit((p.scheme, p.netloc, p.path, urlencode(pairs), ""))
        body = None
    elif method == "POST" and isinstance(body, dict) and encoding != "form":
        # Use the collector's positively identified JSON/GraphQL pagination positions.
        from .recipes import CollectionRecipe, initial_body, initial_plan

        try:
            recipe = CollectionRecipe(url=url, method="POST", read_only=True, json_body=body)
            body = initial_body(initial_plan(recipe, body), body)
        except ValueError:
            pass
    return {
        "url": url,
        "method": method,
        "body_hash": fingerprint(body),
        **({"body_encoding": "form"} if encoding == "form" else {}),
    }


def binding_key(identity, context):
    return fingerprint([identity, context])


def selected_headers(headers):
    return {
        k.lower(): v
        for k, v in headers.items()
        if isinstance(k, str)
        and k.lower() in AUTH_HEADERS
        and isinstance(v, str)
        and len(v) <= 16384
        and not re.search(r"[\r\n\x00]", v)
    }


def observe(profile, url, headers, method="GET", body=None, *, allow_rotation=False, body_encoding=None):
    from .arcgis_credentials import separate

    if not profile.permits(url):
        return ""
    _, _, parameters, encoding = separate(url, method, body, body_encoding)
    context = request_context(url, method, body, encoding)
    key = binding_key(profile.data["id"], context)
    registry = profile.data.setdefault("access_bindings", {})
    chosen = selected_headers(headers)
    old = registry.get(key)
    if old:
        validate(profile, key, old)
        if old["headers"] == chosen and old.get("parameters", []) == parameters:
            return key
        if not allow_rotation:
            raise ValueError("Credential binding changed; prepare and verify the session before renewal")
    elif len(registry) >= MAX_BINDINGS:
        raise ValueError("Credential binding capacity reached")
    entry = dict(
        context=context, headers=chosen, revision=(old or {}).get("revision", 0) + 1, observed_at=time.time()
    )
    if parameters:
        entry["parameters"] = parameters
    entry["integrity_hash"] = fingerprint(entry)
    registry[key] = entry
    profile.dirty = True
    return key


def validate(profile, key, entry):
    from .arcgis_credentials import apply, separate

    try:
        value = {k: v for k, v in entry.items() if k != "integrity_hash"}
        context = entry["context"]
        if (
            entry["integrity_hash"] != fingerprint(value)
            or binding_key(profile.data["id"], context) != key
            or not profile.permits(context["url"])
            or selected_headers(entry["headers"]) != entry["headers"]
            or not isinstance(entry["revision"], int)
            or entry["revision"] < 1
        ):
            raise ValueError()
        if "parameters" in entry:
            parameters = entry["parameters"]
            if not isinstance(parameters, list) or not 1 <= len(parameters) <= 2:
                raise ValueError()
            if any(
                set(p) != {"location", "name", "value"} or p["location"] not in {"query", "form"}
                for p in parameters
            ):
                raise ValueError()
            encoding = context.get("body_encoding", "json")
            url, body = apply(
                context["url"], context["method"], {} if encoding == "form" else None, encoding, parameters
            )
            if separate(url, context["method"], body, encoding)[2] != parameters:
                raise ValueError()
    except (KeyError, TypeError, AttributeError, ValueError):
        raise ValueError("Credential binding integrity verification failed") from None


def material_fingerprint(data):
    return fingerprint(
        {
            k: data.get(k)
            for k in (
                "id",
                "origins",
                "storage",
                "tab_storage",
                "headers",
                "user_agent",
                "credential_policy",
                "access_bindings",
            )
        }
    )
