"""
API/site vector discovery — find the data doors most scrapers walk past.
=======================================================================
Beyond the visible HTML and the APIs that fire during a browse, sites expose data
through well-known conventions. This probes for all of them on one domain:

  • GraphQL      — detect the endpoint, run INTROSPECTION (dumps the full schema →
                   you can then query everything the API can return)
  • OpenAPI/Swagger — /openapi.json, /swagger.json, /api-docs → the complete
                   endpoint + schema map
  • CMS REST     — WordPress /wp-json/wp/v2/ (posts/pages/users/media as JSON),
                   Drupal /jsonapi
  • Site structure — sitemap.xml (+ index), robots.txt (hidden paths + sitemaps),
                   RSS/Atom feeds, DCAT /data.json (gov dataset catalogs)

Each hit tells you exactly how to pull structured data. Deterministic. No LLM.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse, urljoin

import httpx

from abom81.config import settings

_H = {"User-Agent": settings.user_agent, "Accept": "application/json, application/xml, text/xml, */*"}
_T = settings.recon_timeout_sec

_INTROSPECTION = ("{__schema{queryType{name}types{name kind fields{name "
                  "type{name kind ofType{name kind}}}}}}")


async def discover_all(url: str) -> dict:
    import asyncio
    parsed = urlparse(url if "://" in url else "https://" + url)
    base = f"{parsed.scheme}://{parsed.netloc}"

    async with httpx.AsyncClient(follow_redirects=True, timeout=_T, headers=_H) as c:
        graphql, openapi, cms, structure = await asyncio.gather(
            _find_graphql(c, base, url),
            _find_openapi(c, base),
            _find_cms(c, base),
            _find_structure(c, base),
            return_exceptions=True,
        )

    def ok(x):
        return x if not isinstance(x, Exception) else {"error": str(x)}

    found = {"domain": parsed.netloc, "graphql": ok(graphql), "openapi": ok(openapi),
             "cms": ok(cms), "structure": ok(structure)}
    vectors = []
    if isinstance(graphql, dict) and graphql.get("endpoint"):
        vectors.append("graphql" + (" (introspection open)" if graphql.get("introspection") else ""))
    if isinstance(openapi, dict) and openapi.get("spec_url"):
        vectors.append("openapi")
    if isinstance(cms, dict) and cms.get("platform"):
        vectors.append(cms["platform"])
    if isinstance(structure, dict):
        vectors += [k for k in ("sitemaps", "feeds", "dcat") if structure.get(k)]
    found["vectors_found"] = vectors
    return found


# ---------------------------------------------------------------------------
# GraphQL + introspection
# ---------------------------------------------------------------------------
async def _find_graphql(c, base, page_url) -> dict:
    candidates = ["/graphql", "/api/graphql", "/graphql/v1", "/v1/graphql",
                  "/query", "/gql", "/api/gql"]
    # also look for a graphql URL referenced in the page
    try:
        html = (await c.get(page_url)).text
        for m in re.findall(r'["\'](/[^"\']*graphql[^"\']*)["\']', html, re.I)[:3]:
            if m not in candidates:
                candidates.insert(0, m)
    except Exception:
        pass

    for path in candidates:
        ep = urljoin(base, path)
        try:
            r = await c.post(ep, json={"query": _INTROSPECTION},
                             headers={"Content-Type": "application/json"})
            if r.status_code < 400:
                data = r.json()
                schema = (data.get("data", {}) or {}).get("__schema")
                if schema:
                    types = [t["name"] for t in schema.get("types", [])
                             if t.get("name") and not t["name"].startswith("__")]
                    queries = []
                    for t in schema.get("types", []):
                        if t.get("name") == (schema.get("queryType", {}) or {}).get("name"):
                            queries = [f["name"] for f in (t.get("fields") or [])]
                    return {"endpoint": ep, "introspection": True,
                            "types": types[:80], "queryable": queries[:80],
                            "note": "Introspection OPEN — full schema recovered; query any field."}
                if "errors" in data or "data" in data:
                    recovered = await _clairvoyance(c, ep)
                    return {"endpoint": ep, "introspection": False,
                            "recovered_fields": recovered,
                            "note": "Introspection disabled — recovered fields via "
                                    "error-suggestion probing (clairvoyance technique)."}
        except Exception:
            continue
    return {"endpoint": None}


async def _clairvoyance(c, endpoint: str, rounds: int = 3) -> list:
    """
    Recover GraphQL field names when introspection is disabled, by abusing the
    'did you mean X' suggestions graphql-js returns for invalid fields (the
    clairvoyance technique). Seeds with a wordlist, harvests suggestions, iterates.
    """
    seeds = ["id", "name", "user", "users", "search", "query", "data", "item",
             "items", "list", "get", "find", "node", "edge", "record", "results",
             "email", "title", "date", "type", "status", "count", "total"]
    discovered = set()
    suggestion_re = re.compile(r"Did you mean ['\"]?([A-Za-z0-9_]+)['\"]?", re.I)
    to_try = list(seeds)
    for _ in range(rounds):
        found_new = False
        for word in list(to_try)[:60]:
            try:
                r = await c.post(endpoint, json={"query": "{ %s }" % word},
                                 headers={"Content-Type": "application/json"})
                errs = r.json().get("errors", [])
                for e in errs:
                    for m in suggestion_re.findall(e.get("message", "")):
                        if m not in discovered:
                            discovered.add(m)
                            found_new = True
            except Exception:
                continue
        to_try = list(discovered)
        if not found_new:
            break
    return sorted(discovered)[:120]


# ---------------------------------------------------------------------------
# OpenAPI / Swagger
# ---------------------------------------------------------------------------
async def _find_openapi(c, base) -> dict:
    paths = ["/openapi.json", "/swagger.json", "/api-docs", "/v2/api-docs",
             "/v3/api-docs", "/api/openapi.json", "/api/swagger.json",
             "/swagger/v1/swagger.json", "/api-docs/v1", "/api/docs.json"]
    for p in paths:
        u = urljoin(base, p)
        try:
            r = await c.get(u)
            if r.status_code < 400 and "json" in r.headers.get("content-type", ""):
                spec = r.json()
                if "openapi" in spec or "swagger" in spec:
                    ep_paths = list((spec.get("paths") or {}).keys())
                    return {"spec_url": u,
                            "version": spec.get("openapi") or spec.get("swagger"),
                            "title": (spec.get("info", {}) or {}).get("title", ""),
                            "endpoint_count": len(ep_paths),
                            "endpoints": ep_paths[:60]}
        except Exception:
            continue
    return {"spec_url": None}


# ---------------------------------------------------------------------------
# CMS REST APIs
# ---------------------------------------------------------------------------
async def _find_cms(c, base) -> dict:
    # WordPress
    try:
        r = await c.get(urljoin(base, "/wp-json/wp/v2/types"))
        if r.status_code < 400 and "json" in r.headers.get("content-type", ""):
            types = r.json()
            if isinstance(types, dict):
                collections = {}
                for t, meta in list(types.items())[:20]:
                    rest = meta.get("rest_base", t) if isinstance(meta, dict) else t
                    collections[t] = urljoin(base, f"/wp-json/wp/v2/{rest}?per_page=100")
                return {"platform": "wordpress", "api_base": urljoin(base, "/wp-json/wp/v2/"),
                        "collections": collections,
                        "note": "WordPress REST — pull posts/pages/users/media as JSON, "
                                "paginate with ?per_page=100&page=N."}
    except Exception:
        pass
    # Drupal JSON:API
    try:
        r = await c.get(urljoin(base, "/jsonapi"))
        if r.status_code < 400 and "json" in r.headers.get("content-type", ""):
            data = r.json()
            links = (data.get("links") or {}) if isinstance(data, dict) else {}
            return {"platform": "drupal", "api_base": urljoin(base, "/jsonapi"),
                    "resources": [k for k in links.keys() if k not in ("self",)][:40],
                    "note": "Drupal JSON:API — each resource is a paginated JSON collection."}
    except Exception:
        pass
    return {"platform": None}


# ---------------------------------------------------------------------------
# Site structure: sitemaps, robots, feeds, DCAT
# ---------------------------------------------------------------------------
async def _find_structure(c, base) -> dict:
    out = {"sitemaps": [], "robots": None, "feeds": [], "dcat": None, "well_known": []}

    # robots.txt (reveals sitemaps + hidden paths)
    try:
        r = await c.get(urljoin(base, "/robots.txt"))
        if r.status_code < 400:
            out["robots"] = True
            for line in r.text.splitlines():
                if line.lower().startswith("sitemap:"):
                    out["sitemaps"].append(line.split(":", 1)[1].strip())
                elif line.lower().startswith("disallow:"):
                    p = line.split(":", 1)[1].strip()
                    if p and p != "/":
                        out.setdefault("disallowed_paths", []).append(p)
            out["disallowed_paths"] = out.get("disallowed_paths", [])[:40]
    except Exception:
        pass

    # default sitemap locations
    for p in ("/sitemap.xml", "/sitemap_index.xml", "/sitemap-index.xml"):
        u = urljoin(base, p)
        if u in out["sitemaps"]:
            continue
        try:
            r = await c.get(u)
            if r.status_code < 400 and ("<urlset" in r.text or "<sitemapindex" in r.text):
                out["sitemaps"].append(u)
        except Exception:
            continue
    out["sitemaps"] = list(dict.fromkeys(out["sitemaps"]))[:20]

    # DCAT data.json (gov open-data catalogs)
    for p in ("/data.json", "/data/data.json"):
        try:
            r = await c.get(urljoin(base, p))
            if r.status_code < 400 and "json" in r.headers.get("content-type", ""):
                spec = r.json()
                n = len(spec.get("dataset", [])) if isinstance(spec, dict) else 0
                if n:
                    out["dcat"] = {"url": urljoin(base, p), "datasets": n}
                    break
        except Exception:
            continue

    # feeds + well-known referenced in the homepage
    try:
        html = (await c.get(base)).text
        for m in re.findall(r'<link[^>]+type=["\']application/(?:rss|atom)\+xml["\'][^>]*href=["\']([^"\']+)', html, re.I):
            out["feeds"].append(urljoin(base, m))
        out["feeds"] = list(dict.fromkeys(out["feeds"]))[:15]
    except Exception:
        pass

    return out


async def autocomplete_enumerate(endpoint: str, param: str = "q",
                                 max_results: int = 2000, depth: int = 2) -> dict:
    """
    Exfiltrate a full dataset from a search/autocomplete endpoint by scanning
    prefixes (a-z, then aa-zz for prefixes that return a full page). The classic
    way to dump an entire catalog from a site that only exposes a search box.

    `endpoint` should contain the query param; e.g. "https://x.gov/api/search?q="
    (or pass the base + `param`). Returns the union of unique result strings.
    """
    import string
    results = {}
    alphabet = string.ascii_lowercase + string.digits
    frontier = list(alphabet)
    seen_prefixes = set()
    page_cap_hits = 0

    def build(u, prefix):
        if "?" in u and u.rstrip().endswith(("=", "?", "&")):
            return u + prefix
        sep = "&" if "?" in u else "?"
        return f"{u}{sep}{param}={prefix}"

    async with httpx.AsyncClient(follow_redirects=True, timeout=_T, headers=_H) as c:
        while frontier and len(results) < max_results:
            prefix = frontier.pop(0)
            if prefix in seen_prefixes:
                continue
            seen_prefixes.add(prefix)
            try:
                r = await c.get(build(endpoint, prefix))
                items = _extract_strings(r.json())
            except Exception:
                continue
            for it in items:
                results[it] = True
            # if this prefix returned a "full" page, recurse deeper
            if len(items) >= 10 and len(prefix) < depth:
                page_cap_hits += 1
                frontier.extend(prefix + ch for ch in alphabet)

    return {"endpoint": endpoint, "unique_results": len(results),
            "prefixes_scanned": len(seen_prefixes), "expanded": page_cap_hits,
            "results": list(results.keys())[:max_results]}


def _extract_strings(data, out=None, depth=0):
    if out is None:
        out = []
    if depth > 4 or len(out) > 500:
        return out
    if isinstance(data, str):
        if 1 < len(data) < 120:
            out.append(data)
    elif isinstance(data, list):
        for x in data:
            _extract_strings(x, out, depth + 1)
    elif isinstance(data, dict):
        # prefer name/label/value/text fields
        for k in ("name", "label", "value", "text", "title", "display"):
            if isinstance(data.get(k), str):
                out.append(data[k])
                return out
        for v in data.values():
            _extract_strings(v, out, depth + 1)
    return out


async def wayback_urls(domain: str, max_urls: int = 5000, match: str = "prefix") -> dict:
    """
    Pull every URL the Wayback Machine has seen for a domain (CDX API) — finds
    gone pages, removed fields, and historical snapshots no live scraper can see.
    `match`: prefix | domain | exact.
    """
    coll = {"prefix": f"{domain}/*", "domain": f"*.{domain}/*", "exact": domain}[match]
    url = "https://web.archive.org/cdx/search/cdx"
    params = {"url": coll, "output": "json", "fl": "original,timestamp,statuscode,mimetype",
              "collapse": "urlkey", "limit": max_urls}
    async with httpx.AsyncClient(follow_redirects=True, timeout=60, headers=_H) as c:
        try:
            rows = (await c.get(url, params=params)).json()
        except Exception as e:
            return {"error": str(e), "urls": []}
    if not rows or len(rows) < 2:
        return {"domain": domain, "url_count": 0, "urls": []}
    header, data = rows[0], rows[1:]
    out = [dict(zip(header, r)) for r in data]
    return {"domain": domain, "url_count": len(out),
            "snapshot_url_template": "https://web.archive.org/web/{timestamp}/{original}",
            "urls": out[:max_urls]}


async def sitemap_urls(sitemap_url: str, max_urls: int = 5000) -> dict:
    """Fetch a sitemap (or sitemap index) and return the URLs it lists."""
    urls, sitemaps = [], [sitemap_url]
    seen = set()
    async with httpx.AsyncClient(follow_redirects=True, timeout=_T, headers=_H) as c:
        while sitemaps and len(urls) < max_urls:
            sm = sitemaps.pop(0)
            if sm in seen:
                continue
            seen.add(sm)
            try:
                xml = (await c.get(sm)).text
            except Exception:
                continue
            # nested sitemap index?
            child = re.findall(r"<sitemap>.*?<loc>(.*?)</loc>", xml, re.S)
            if child:
                sitemaps.extend(child[:50])
            for loc in re.findall(r"<url>.*?<loc>(.*?)</loc>", xml, re.S):
                urls.append(loc.strip())
                if len(urls) >= max_urls:
                    break
    return {"sitemap": sitemap_url, "url_count": len(urls), "urls": urls[:max_urls]}
