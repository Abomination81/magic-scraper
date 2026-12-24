"""
API reverse-engineering — map a site's ENTIRE queryable API, not one endpoint.
=============================================================================
Deep capture (the Chrome extension) grabs real API requests + response bodies.
This module turns that raw traffic — plus live probing — into a complete map:

  • the endpoint, method, and response container/shape
  • the full field schema (from real responses)
  • the pagination mechanism AND the true max page size (probed, not guessed)
  • the queryable parameter surface (Socrata SoQL, ArcGIS query, generic filters)
  • a ready-to-use blueprint fragment

Inspired by mitmproxy2swagger (traffic → OpenAPI) but integrated directly with
Abom81 Scraper's memory + live httpx probing. Deterministic. No LLM.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse, parse_qs

import httpx

from abom81.config import settings


# Known query vocabularies per platform — so probing is targeted, not random.
_SOCRATA_PARAMS = {
    "limit": "$limit", "offset": "$offset", "select": "$select",
    "where": "$where", "order": "$order", "group": "$group", "q": "$q",
}
_ARCGIS_PARAMS = {
    "where": "where", "outFields": "outFields", "resultOffset": "resultOffset",
    "resultRecordCount": "resultRecordCount", "f": "f", "orderByFields": "orderByFields",
    "returnCountOnly": "returnCountOnly", "geometry": "geometry",
}


async def map_api(url: str, sample_body: str = "", known_schema: dict | None = None) -> dict:
    """
    Probe a single API endpoint and return a full capability map.

    Args:
        url:          the endpoint URL (query string is inspected for hints)
        sample_body:  an optional captured response body (skips the first fetch)
        known_schema: optional deep-captured schema {fields, container} for this url

    Returns a dict describing platform, fields, pagination (with probed max page
    size), the queryable parameter surface, total record count if discoverable,
    and a blueprint fragment ready to drop into generate_scraper.
    """
    parsed = urlparse(url)
    base = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    existing_qs = parse_qs(parsed.query)
    platform = _platform_of(url)

    result = {
        "endpoint": base,
        "platform": platform,
        "method": "GET",
        "fields": (known_schema or {}).get("fields", []),
        "container": (known_schema or {}).get("container", ""),
        "pagination": {},
        "query_surface": {},
        "total_records": None,
        "probes": [],
        "blueprint_fragment": {},
        "notes": [],
    }

    headers = {"User-Agent": settings.user_agent, "Accept": "application/json"}
    async with httpx.AsyncClient(follow_redirects=True, timeout=settings.recon_timeout_sec,
                                 headers=headers) as client:
        # 1. Get a baseline response (or use the captured sample)
        first = None
        if sample_body:
            first = _try_json(sample_body)
        if first is None:
            try:
                r = await client.get(base, params={_first_param(platform, "limit"): 1}
                                     if platform in ("socrata", "arcgis") else None)
                result["probes"].append({"probe": "baseline", "status": r.status_code})
                first = _try_json(r.text)
            except Exception as e:
                result["notes"].append(f"baseline fetch failed: {type(e).__name__}: {e}")
                return result

        if first is not None and not result["fields"]:
            fields, container = _fields_and_container(first)
            result["fields"], result["container"] = fields, container

        # 2. Platform-specific probing
        if platform == "socrata":
            await _probe_socrata(client, base, result)
        elif platform == "arcgis":
            await _probe_arcgis(client, base, result)
        else:
            await _probe_generic(client, base, existing_qs, result)

    result["blueprint_fragment"] = _to_blueprint(url, result)
    return result


# ---------------------------------------------------------------------------
# Socrata — probe $limit ceiling, count, filterable columns
# ---------------------------------------------------------------------------
async def _probe_socrata(client, base, result):
    result["query_surface"] = {
        "filter_params": list(_SOCRATA_PARAMS.values()),
        "example_where": "$where=<column> > 100 AND <column> = 'X'",
        "example_select": "$select=col1,col2,count(*)",
        "supports_aggregation": True,
        "columns": result["fields"],
    }
    # Max page size: Socrata caps $limit; probe common ceilings
    result["pagination"] = {"type": "offset", "param": "$offset",
                            "limit_param": "$limit", "page_size": 1000}
    for size in (50000, 10000, 5000, 1000):
        try:
            r = await client.get(base, params={"$limit": size, "$select": ":id"})
            if r.status_code == 200 and isinstance(_try_json(r.text), list):
                result["pagination"]["page_size"] = min(size, 50000)
                result["probes"].append({"probe": f"limit={size}", "ok": True})
                break
            result["probes"].append({"probe": f"limit={size}", "status": r.status_code})
        except Exception:
            continue
    # Total count via count(*)
    try:
        r = await client.get(base, params={"$select": "count(*)"})
        data = _try_json(r.text)
        if isinstance(data, list) and data:
            cnt = next(iter(data[0].values()), None)
            result["total_records"] = int(cnt) if str(cnt).isdigit() else None
    except Exception:
        pass


# ---------------------------------------------------------------------------
# ArcGIS FeatureServer — probe maxRecordCount, count, fields
# ---------------------------------------------------------------------------
async def _probe_arcgis(client, base, result):
    result["query_surface"] = {
        "filter_params": list(_ARCGIS_PARAMS.values()),
        "example_where": "where=STATE='AZ' AND YEAR>2020",
        "example_outfields": "outFields=*",
        "supports_geometry": True,
        "columns": result["fields"],
    }
    result["pagination"] = {"type": "offset", "param": "resultOffset",
                            "limit_param": "resultRecordCount", "page_size": 1000}
    # Service metadata often exposes maxRecordCount
    meta_url = re.sub(r"/query/?$", "", base)
    try:
        r = await client.get(meta_url, params={"f": "json"})
        meta = _try_json(r.text)
        if isinstance(meta, dict):
            mrc = meta.get("maxRecordCount")
            if mrc:
                result["pagination"]["page_size"] = int(mrc)
                result["probes"].append({"probe": "maxRecordCount", "value": mrc})
            if meta.get("fields"):
                result["fields"] = [f.get("name") for f in meta["fields"] if f.get("name")]
    except Exception:
        pass
    # Total count
    try:
        r = await client.get(base, params={"where": "1=1", "returnCountOnly": "true", "f": "json"})
        meta = _try_json(r.text)
        if isinstance(meta, dict) and "count" in meta:
            result["total_records"] = meta["count"]
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Generic JSON API — infer pagination style + page size from behavior
# ---------------------------------------------------------------------------
async def _probe_generic(client, base, existing_qs, result):
    # Detect pagination params already present in the captured URL
    keys = {k.lower() for k in existing_qs}
    ptype, param, size_param = "unknown", "", ""
    if keys & {"offset", "start", "skip"}:
        ptype = "offset"
        param = next(iter(keys & {"offset", "start", "skip"}))
    elif keys & {"page", "pagenum", "p"}:
        ptype = "page"
        param = next(iter(keys & {"page", "pagenum", "p"}))
    elif keys & {"cursor", "after", "next"}:
        ptype = "cursor"
        param = next(iter(keys & {"cursor", "after", "next"}))
    for sp in ("limit", "per_page", "pagesize", "count", "size", "rows"):
        if sp in keys:
            size_param = sp
            break
    result["pagination"] = {"type": ptype, "param": param or "offset",
                            "limit_param": size_param or "limit", "page_size": 100}
    result["query_surface"] = {
        "observed_params": list(existing_qs.keys()),
        "columns": result["fields"],
        "note": "Generic API — pagination inferred from the captured query string.",
    }
    # Probe a larger page size to find the real ceiling
    if size_param:
        for size in (1000, 500, 200, 100):
            try:
                r = await client.get(base, params={**{k: v[0] for k, v in existing_qs.items()},
                                                   size_param: size})
                data = _try_json(r.text)
                if r.status_code == 200 and data is not None:
                    result["pagination"]["page_size"] = size
                    result["probes"].append({"probe": f"{size_param}={size}", "ok": True})
                    break
            except Exception:
                continue


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _platform_of(url: str) -> str:
    u = url.lower()
    if "/resource/" in u and (".json" in u or "socrata" in u):
        return "socrata"
    if "featureserver" in u or "mapserver" in u:
        return "arcgis"
    return "generic"


def _first_param(platform, kind):
    if platform == "socrata":
        return _SOCRATA_PARAMS.get(kind, kind)
    if platform == "arcgis":
        return {"limit": "resultRecordCount"}.get(kind, kind)
    return kind


def _try_json(text):
    if not text:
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


def _fields_and_container(data):
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return list(data[0].keys()), "array_root"
    if isinstance(data, dict):
        for k in ("features", "results", "data", "records", "items", "rows", "value"):
            v = data.get(k)
            if isinstance(v, list) and v and isinstance(v[0], dict):
                f = v[0]
                if isinstance(f.get("attributes"), dict):
                    return list(f["attributes"].keys()), k
                if isinstance(f.get("properties"), dict):
                    return list(f["properties"].keys()), k
                return list(f.keys()), k
        return list(data.keys()), ""
    return [], ""


def _to_blueprint(url: str, result: dict) -> dict:
    return {
        "url": url,
        "strategy": f"{result['platform']}_api",
        "tools": [{"name": "rnet", "reason": "fast TLS-impersonating client for a clean API"}],
        "api_endpoints": [{"url": result["endpoint"], "method": result["method"], "params": {}}],
        "pagination": result["pagination"],
        "data_fields": result["fields"][:100],
        "notes": f"Reverse-engineered API: {result.get('total_records', '?')} total records; "
                 f"page_size probed to {result['pagination'].get('page_size')}.",
    }
