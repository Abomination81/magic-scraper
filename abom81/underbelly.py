"""
Soft-underbelly finder — scrape the least-defended surface, not the front door.
==============================================================================
Sites fortify `www` and routinely leave a softer surface wide open: the mobile /
API subdomain the app itself calls, AMP pages, feeds, sitemaps, or a cached copy
someone already scraped. Finding and using that surface sidesteps anti-bot
entirely — far cheaper than beating it. This probes, in parallel, the surfaces
that are usually weaker (or unprotected):

  • API subdomains + paths — api./m./mobile. hosts, /api, /graphql, /wp-json,
    ?rest_route=, Drupal /jsonapi, /v1|/v2, .json appends
  • AMP pages — amp. / /amp (lighter, less-defended HTML)
  • Feeds & maps — /sitemap.xml, /rss, /feed, /atom.xml (structured, no HTML gate)
  • Cache fallback — the Wayback Machine copy when the live site blocks you

Each candidate is fetched (cheap HTTP), classified (data? blocked? empty?), and
ranked so the caller replays the best open surface with paginate_all/harvest_auto.
Reuses smart_fetch + the JSON envelope detector. Deterministic. No LLM.
"""

from __future__ import annotations

import asyncio
from urllib.parse import urlparse

from abom81.util import load_json, extract_records, json_headers


def _candidates(url: str) -> list[dict]:
    p = urlparse(url if "://" in url else "https://" + url)
    host = p.netloc
    root = host[4:] if host.startswith("www.") else host
    base = f"{p.scheme}://{host}"
    rbase = f"{p.scheme}://{root}"
    path = p.path if p.path not in ("", "/") else ""
    out = []

    def add(kind, u):
        out.append({"kind": kind, "url": u})

    # API subdomains + common API roots (the surface the app itself uses)
    for sub in ("api", "m", "mobile", "rest", "gateway", "data"):
        add("api_subdomain", f"{p.scheme}://{sub}.{root}/")
    for ap in ("/api", "/api/v1", "/api/v2", "/graphql", "/wp-json",
               "/jsonapi", "/rest", "/v1", "/v2"):
        add("api_path", rbase + ap)
    add("rest_route", f"{rbase}/?rest_route=/")
    # .json append on the current path (Reddit/Discourse/Rails-style)
    if path:
        add("json_append", f"{base}{path.rstrip('/')}.json")
    # AMP
    add("amp", f"{p.scheme}://amp.{root}/")
    if path:
        add("amp_path", f"{base}{path.rstrip('/')}/amp")
    # feeds + maps
    for f in ("/sitemap.xml", "/sitemap_index.xml", "/rss", "/feed", "/feed/",
              "/atom.xml", "/rss.xml"):
        add("feed", rbase + f)
    return out


def _classify(status: int, text: str, ct: str) -> dict:
    low = (text or "")[:4000].lower()
    blocked_markers = ("cdn-cgi", "captcha", "incapsula", "datadome", "just a moment",
                       "access denied", "attention required", "kpsdk")
    if status is None or status >= 500:
        return {"kind": "error", "protected": None}
    if status in (401, 403, 429) or any(m in low for m in blocked_markers):
        return {"kind": "blocked", "protected": True}
    if status == 404:
        return {"kind": "not_found", "protected": False}
    recs = extract_records(load_json(text)) if ("json" in ct or text[:1].strip() in "[{") else None
    if recs:
        return {"kind": "data", "protected": False, "record_count": len(recs),
                "sample_keys": list(recs[0].keys())[:10] if isinstance(recs[0], dict) else []}
    if "xml" in ct or "<urlset" in low or "<rss" in low or "<feed" in low:
        return {"kind": "feed_xml", "protected": False}
    if status < 400 and len(text) > 300:
        return {"kind": "html_ok", "protected": False}
    return {"kind": "empty", "protected": False}


def _score(cand: dict) -> int:
    c = cand.get("class", {})
    if c.get("kind") == "data":
        return 100 + min(50, c.get("record_count", 0))
    return {"feed_xml": 60, "html_ok": 40, "not_found": 5,
            "blocked": 0, "empty": 10, "error": 0}.get(c.get("kind"), 0)


async def _probe(url: str, client) -> dict:
    try:
        r = await client.get(url)
        return {"status": r.status_code, "text": r.text,
                "ct": r.headers.get("content-type", "")}
    except Exception as e:
        return {"status": None, "text": "", "ct": "", "error": str(e)[:80]}


async def find_soft_targets(url: str, include_wayback: bool = True,
                            max_probes: int = 24) -> dict:
    """
    Probe a site's least-defended surfaces and rank the ones that returned data or
    open HTML/feeds above the blocked front door. Returns {ok, best, open_surfaces,
    candidates, wayback}. `best` is the surface most worth scraping instead of the
    protected page.
    """
    import httpx
    cands = _candidates(url)[:max_probes]
    async with httpx.AsyncClient(timeout=15, follow_redirects=True,
                                 headers=json_headers()) as c:
        results = await asyncio.gather(*[_probe(x["url"], c) for x in cands])
    for cand, res in zip(cands, results):
        cand["status"] = res["status"]
        cand["class"] = _classify(res["status"], res["text"], res["ct"])
    for cand in cands:
        cand["score"] = _score(cand)
    cands.sort(key=lambda x: x["score"], reverse=True)
    open_ = [c for c in cands if c["class"]["kind"] in ("data", "feed_xml", "html_ok")]
    best = open_[0] if open_ else None

    wayback = None
    if include_wayback:
        wayback = await _wayback(url)

    return {"ok": True, "url": url,
            "best": {k: best[k] for k in ("kind", "url", "status", "class")} if best else None,
            "open_surfaces": len(open_),
            "candidates": [{"kind": c["kind"], "url": c["url"], "status": c["status"],
                            "result": c["class"]["kind"],
                            "records": c["class"].get("record_count")} for c in cands[:20]],
            "wayback": wayback,
            "note": ("Scrape `best.url` (open surface) instead of the fortified page — "
                     "feed it to harvest_auto/paginate_all." if best else
                     "No open alternate found; try capture_apis on the rendered page, "
                     "or the Wayback copy if the live site blocks you.")}


async def _wayback(url: str) -> dict:
    """The most recent Wayback Machine snapshot — a free cached copy when live blocks."""
    import httpx
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as c:
            r = await c.get("https://archive.org/wayback/available", params={"url": url})
            snap = (r.json().get("archived_snapshots") or {}).get("closest") or {}
            if snap.get("available"):
                return {"available": True, "url": snap.get("url"), "timestamp": snap.get("timestamp")}
    except Exception:
        pass
    return {"available": False}
