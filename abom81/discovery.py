"""
Auto source-discovery — turn a known-site memory into millions of data endpoints.
============================================================================
Instead of hand-adding sites, enumerate structured-data endpoints programmatically
across the open-data federations. Every one of these is a live, mostly auth-free
API; each dataset comes with a direct download/query URL you can scrape.

Sources (all verified live, 2026):
  • Socrata Discovery — ONE endpoint → ~110k datasets across ~300 gov domains
  • CKAN Action API  — millions of datasets across ~900 portals (EU alone ~1.75M)
  • ArcGIS Hub       — hundreds of thousands of geospatial feature layers
  • OpenDataSoft     — ~100k federated datasets

Each result is normalized to {domain, title, api_url, format, source, category}
so it drops straight into Abom81 Scraper's memory + TF-IDF similarity loop.
Deterministic. No LLM.
"""

from __future__ import annotations

import httpx

from abom81.config import settings

_UA = {"User-Agent": settings.user_agent, "Accept": "application/json"}
_TIMEOUT = 30


async def _get(client, url, params=None):
    r = await client.get(url, params=params)
    r.raise_for_status()
    return r.json()


# ---------------------------------------------------------------------------
# Socrata Discovery — single cross-domain endpoint
# ---------------------------------------------------------------------------
async def discover_socrata(query: str = "", domain: str = "", limit: int = 50,
                           region: str = "us") -> list[dict]:
    """Search every public Socrata portal at once. region: us | eu."""
    base = f"https://api.{region}.socrata.com/api/catalog/v1"
    params = {"limit": min(limit, 100), "only": "dataset"}
    if query:
        params["q"] = query
    if domain:
        params["domains"] = domain
    out = []
    async with httpx.AsyncClient(headers=_UA, timeout=_TIMEOUT, follow_redirects=True) as c:
        data = await _get(c, base, params)
        for r in data.get("results", []):
            res = r.get("resource", {})
            meta = r.get("metadata", {})
            dom = meta.get("domain", "")
            rid = res.get("id", "")
            out.append({
                "domain": dom,
                "title": res.get("name", ""),
                "api_url": f"https://{dom}/resource/{rid}.json" if dom and rid else r.get("link", ""),
                "format": "socrata_json",
                "source": "socrata",
                "category": (r.get("classification", {}) or {}).get("domain_category", ""),
                "description": (res.get("description", "") or "")[:200],
                "updated": res.get("updatedAt", ""),
            })
    return out


# ---------------------------------------------------------------------------
# CKAN Action API — per-portal
# ---------------------------------------------------------------------------
async def discover_ckan(portal: str, query: str = "", rows: int = 50,
                        fmt: str = "") -> list[dict]:
    """
    Search a CKAN portal. `portal` = base URL (e.g. https://data.europa.eu, but
    note EU uses /api/hub/search/ckan). Filters to a resource format if `fmt` set.
    """
    portal = portal.rstrip("/")
    # EU portal has a nonstandard base
    if "data.europa.eu" in portal:
        base = "https://data.europa.eu/api/hub/search/ckan/package_search"
    else:
        base = f"{portal}/api/3/action/package_search"
    params = {"rows": min(rows, 1000), "start": 0}
    if query:
        params["q"] = query
    if fmt:
        params["fq"] = f"res_format:{fmt.upper()}"
    out = []
    async with httpx.AsyncClient(headers=_UA, timeout=_TIMEOUT, follow_redirects=True) as c:
        data = await _get(c, base, params)
        result = data.get("result", {})
        host = portal.replace("https://", "").replace("http://", "")
        for pkg in result.get("results", []):
            resources = pkg.get("resources", [])
            dl = next((r.get("url") for r in resources if r.get("url")), "")
            fmts = sorted({(r.get("format") or "").upper() for r in resources if r.get("format")})
            out.append({
                "domain": host,
                "title": pkg.get("title", pkg.get("name", "")),
                "api_url": dl,
                "format": ",".join(fmts)[:60] or "ckan",
                "source": "ckan",
                "category": ",".join(g.get("title", "") for g in pkg.get("groups", []))[:60],
                "description": (pkg.get("notes", "") or "")[:200],
                "n_resources": len(resources),
            })
    return out


# ---------------------------------------------------------------------------
# ArcGIS Hub — geospatial layers
# ---------------------------------------------------------------------------
async def discover_arcgis(query: str = "", limit: int = 50) -> list[dict]:
    """Search ArcGIS Hub across thousands of organizations (OGC API)."""
    base = "https://hub.arcgis.com/api/search/v1/collections/dataset/items"
    params = {"limit": min(limit, 100)}
    if query:
        params["q"] = query
    out = []
    async with httpx.AsyncClient(headers=_UA, timeout=_TIMEOUT, follow_redirects=True) as c:
        data = await _get(c, base, params)
        for feat in data.get("features", []):
            p = feat.get("properties", {})
            url = p.get("url", "") or p.get("landingPage", "")
            out.append({
                "domain": (url.split("/")[2] if "://" in url else p.get("source", "")),
                "title": p.get("title", ""),
                "api_url": (url.rstrip("/") + "/query?where=1=1&outFields=*&f=geojson") if "FeatureServer" in url or "MapServer" in url else url,
                "format": "geojson",
                "source": "arcgis_hub",
                "category": ",".join(p.get("categories", []))[:60] if isinstance(p.get("categories"), list) else "",
                "description": (p.get("description", "") or "")[:200],
            })
    return out


# ---------------------------------------------------------------------------
# OpenDataSoft — federated
# ---------------------------------------------------------------------------
async def discover_opendatasoft(query: str = "", limit: int = 50,
                                portal: str = "data.opendatasoft.com") -> list[dict]:
    base = f"https://{portal}/api/explore/v2.1/catalog/datasets"
    params = {"limit": min(limit, 100)}
    if query:
        params["where"] = f'"{query}"'
    out = []
    async with httpx.AsyncClient(headers=_UA, timeout=_TIMEOUT, follow_redirects=True) as c:
        data = await _get(c, base, params)
        for ds in data.get("results", []):
            did = ds.get("dataset_id", "")
            meta = ds.get("metas", {}).get("default", {}) if isinstance(ds.get("metas"), dict) else {}
            out.append({
                "domain": portal,
                "title": meta.get("title", did),
                "api_url": f"https://{portal}/api/explore/v2.1/catalog/datasets/{did}/records",
                "format": "ods_json",
                "source": "opendatasoft",
                "category": ",".join(meta.get("theme", []) or [])[:60] if isinstance(meta.get("theme"), list) else "",
                "description": (meta.get("description", "") or "")[:200],
            })
    return out


# ---------------------------------------------------------------------------
# Unified search across all federations
# ---------------------------------------------------------------------------
async def discover(query: str, sources: list[str] | None = None,
                   per_source: int = 25) -> dict:
    """
    Search all open-data federations at once for `query` and return normalized,
    scrapable endpoints. sources defaults to the ones needing no portal list.
    """
    import asyncio
    sources = sources or ["socrata", "arcgis", "opendatasoft"]
    tasks = {}
    if "socrata" in sources:
        tasks["socrata"] = discover_socrata(query, limit=per_source)
    if "arcgis" in sources:
        tasks["arcgis"] = discover_arcgis(query, limit=per_source)
    if "opendatasoft" in sources:
        tasks["opendatasoft"] = discover_opendatasoft(query, limit=per_source)

    results, errors = [], {}
    done = await asyncio.gather(*tasks.values(), return_exceptions=True)
    for name, res in zip(tasks.keys(), done):
        if isinstance(res, Exception):
            errors[name] = f"{type(res).__name__}: {res}"
        else:
            results.extend(res)
    return {"query": query, "count": len(results), "sources_ok": [k for k in tasks if k not in errors],
            "errors": errors, "endpoints": results}
