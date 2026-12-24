"""Content-addressed private request templates; catalogs expose only an opaque reference."""

from __future__ import annotations

import hashlib
import json
import os

from .artifacts import atomic_write
from .sessions import profile_path
from .state_paths import data_dir

DEFAULT_REQUESTS = data_dir() / "requests"
MAX_REQUEST = 200_000


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def save_request(url, method, body, directory=None, *, body_encoding="json"):
    if body_encoding not in ("json", "form"):
        raise ValueError("Unsupported request template encoding")
    if body_encoding == "form":
        from .arcgis_credentials import separate

        # Form tokens belong to a rotating profile, never immutable request templates.
        url, body, parameters, _ = separate(url, method, body, body_encoding)
        if parameters:
            raise ValueError("Capture form credentials in a scoped profile before saving the template")
    raw = encode(
        {
            "url": url,
            "method": method,
            "body": body,
            **({"body_encoding": "form"} if body_encoding == "form" else {}),
        }
    )
    if len(raw.encode()) > MAX_REQUEST:
        raise ValueError("Request template exceeds 200 KB")
    identity = hashlib.sha256(raw.encode()).hexdigest()
    path = profile_path(identity, directory or DEFAULT_REQUESTS)
    if path.is_symlink():
        raise ValueError("Request template cannot be a symbolic link")
    atomic_write(path, raw)
    return identity


def load_request(reference, directory=None):
    if len(reference) != 64 or any(c not in "0123456789abcdef" for c in reference):
        raise ValueError("Invalid request template reference")
    path = profile_path(reference, directory or DEFAULT_REQUESTS)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_REQUEST:
        raise ValueError("Request template missing, unsafe, or oversized")
    if os.name != "nt" and path.stat().st_mode & 0o077:
        raise ValueError("Request template must have private permissions (0600)")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != reference:
        raise ValueError("Request template failed integrity verification")
    try:
        result = json.loads(raw)
        if (
            set(result) not in ({"url", "method", "body"}, {"url", "method", "body", "body_encoding"})
            or ("body_encoding" in result and result["body_encoding"] != "form")
            or not isinstance(result["body"], dict)
            or not isinstance(result["url"], str)
            or not isinstance(result["method"], str)
        ):
            raise ValueError()
        from .urls import normalize_url

        normalize_url(result["url"])
        if result.get("body_encoding") == "form":
            from .arcgis_credentials import separate

            if separate(result["url"], result["method"], result["body"], "form")[2]:
                raise ValueError()
        return result
    except (ValueError, TypeError):
        raise ValueError("Invalid request template") from None
