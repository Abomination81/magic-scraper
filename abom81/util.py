"""
Shared primitives used across the toolbox.
==========================================
One home for the small helpers that were previously copy-pasted into a dozen
modules: JSON parsing, pulling the record list out of an arbitrary API envelope,
resolving the proxy, and building request headers. Keeping them here is what lets
the rest of the code stay universal — every module speaks the same envelope and
the same fetch defaults.

Deterministic. No LLM.
"""

from __future__ import annotations

import os
from typing import Any

from abom81.config import settings

# Keys that commonly wrap a list of records in a JSON API envelope, in priority
# order. `features` (ArcGIS/GeoJSON) and `value` (OData) sit alongside the usual
# REST containers so one extractor covers every platform we target.
CONTAINER_KEYS = ("features", "results", "data", "records", "items", "rows", "value", "d")

# Query params sites use to control page size, checked in this order. Includes
# overrides a site's own UI never exposes (ArcGIS resultRecordCount, OData top…).
SIZE_PARAMS = ("$limit", "limit", "per_page", "pageSize", "page_size", "count",
               "rows", "size", "resultRecordCount", "maxRecords", "n", "take", "top")


def load_json(text: str | bytes | bytearray) -> Any | None:
    """Parse JSON with orjson when available, else stdlib. Returns None on failure."""
    if text is None:
        return None
    try:
        import orjson
        return orjson.loads(text if isinstance(text, (bytes, bytearray)) else text.encode())
    except Exception:
        try:
            import json
            return json.loads(text)
        except Exception:
            return None


def extract_records(data: Any, unwrap: bool = False) -> list | None:
    """
    Pull the list of record dicts out of an arbitrary JSON envelope.

    Handles a bare list, or a dict wrapping the list under any CONTAINER_KEYS
    entry. With `unwrap`, ArcGIS/GeoJSON rows are flattened to their
    `attributes`/`properties` payload. Returns None when no record list is found.
    """
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in CONTAINER_KEYS:
            v = data.get(k)
            if isinstance(v, list):
                if unwrap:
                    return [(r.get("attributes") or r.get("properties") or r)
                            if isinstance(r, dict) else r for r in v]
                return v
    return None


def resolve_proxy() -> str | None:
    """Single proxy URL from the ABOM81_PROXY env var or config (None = direct)."""
    env = os.getenv("ABOM81_PROXY")
    if env:
        return env
    if settings.proxy.get("enabled"):
        return settings.proxy.get("url") or None
    return None


def proxy_list() -> list[str | None]:
    """
    List of proxies for rotation, from ABOM81_PROXIES (comma-separated) or the
    single configured proxy. Always non-empty; `[None]` means "go direct".
    """
    raw = os.getenv("ABOM81_PROXIES", "")
    if raw:
        return [p.strip() for p in raw.split(",") if p.strip()]
    one = resolve_proxy()
    return [one] if one else [None]


def default_headers(accept: str = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8") -> dict:
    """Baseline request headers (realistic UA + Accept + language)."""
    return {
        "User-Agent": settings.user_agent,
        "Accept": accept,
        "Accept-Language": "en-US,en;q=0.9",
    }


def json_headers() -> dict:
    """Request headers tuned for JSON APIs."""
    return default_headers(accept="application/json, text/html;q=0.9, */*;q=0.8")
