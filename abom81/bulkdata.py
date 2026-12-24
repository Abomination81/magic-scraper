"""
Bulk-data finder — don't scrape a search form to rebuild a downloadable database.
================================================================================
Before grinding through a paginated search, check whether the WHOLE dataset is
published or sold as a bulk file. Most gov sources (Secretary of State, assessors,
courts, licensing) offer the full entity database as a flat download, an open-data
dataset, or a DCAT catalog entry. Finding it turns days of scraping into one GET.

Aggregates signals:
  • common bulk-download paths (/download, /data, /bulk, /export, *.csv/*.zip)
  • open-data catalogs for the domain (Socrata / CKAN via discovery.py)
  • DCAT /data.json + sitemap download links (via api_discovery.py)
  • known bulk-data landing pages ("business list", "data extract", "bulk data")
  • FOIA / public-records pointers

Deterministic. No LLM. Ranks candidates by how likely they are the full dataset.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse, urljoin

import httpx

from abom81.config import settings

_H = {"User-Agent": settings.user_agent, "Accept": "text/html,application/json,*/*"}
_T = settings.recon_timeout_sec

# Paths worth probing for a bulk dump.
_BULK_PATHS = [
    "/download", "/downloads", "/data", "/data/download", "/bulk", "/bulkdata",
    "/bulk-data", "/export", "/datasets", "/open-data", "/opendata", "/data.json",
    "/business/download", "/businesslist", "/business-list", "/data-extract",
    "/publicrecords", "/public-records", "/reports", "/api",
]
_BULK_EXT = (".csv", ".zip", ".txt", ".tsv", ".json", ".xlsx", ".xml", ".gz", ".parquet")
_BULK_WORDS = ("bulk", "download", "data extract", "full data", "entire database",
               "complete list", "business list", "data file", "flat file",
               "public records", "data set", "dataset", "export", "ftp")


async def find_bulk_data(url_or_domain: str) -> dict:
    """
    Find candidate bulk-download sources for a site. Returns ranked candidates +
    which discovery channels hit. Call BEFORE building a search scraper.
    """
    import asyncio
    parsed = urlparse(url_or_domain if "://" in url_or_domain else "https://" + url_or_domain)
    base = f"{parsed.scheme}://{parsed.netloc}"
    domain = parsed.netloc

    candidates: list[dict] = []
    channels = {}

    async with httpx.AsyncClient(follow_redirects=True, timeout=_T, headers=_H) as c:
        # 1. Probe common bulk paths + scan their pages for download links
        async def probe(path):
            u = urljoin(base, path)
            try:
                r = await c.get(u)
                if r.status_code >= 400:
                    return
                ct = r.headers.get("content-type", "")
                # a direct file?
                if any(e in ct for e in ("csv", "zip", "octet-stream", "excel")) or \
                        any(u.lower().endswith(e) for e in _BULK_EXT):
                    candidates.append({"url": u, "type": "direct_file", "source": "path_probe",
                                       "content_type": ct, "score": 8})
                    return
                # DCAT data.json
                if path == "/data.json" and "json" in ct:
                    try:
                        n = len((r.json() or {}).get("dataset", []))
                        if n:
                            candidates.append({"url": u, "type": "dcat_catalog",
                                               "datasets": n, "source": "dcat", "score": 9})
                    except Exception:
                        pass
                    return
                # an HTML page — scan for download links + bulk wording
                _scan_page(r.text, u, base, candidates)
            except Exception:
                return
        await asyncio.gather(*[probe(p) for p in _BULK_PATHS])
        channels["path_probe"] = True

        # 2. Homepage download links + bulk wording
        try:
            home = (await c.get(base)).text
            _scan_page(home, base, base, candidates)
        except Exception:
            pass

    # 3. Open-data catalogs (Socrata/CKAN) mentioning this org
    try:
        from abom81 import discovery
        org = domain.split(".")[-2] if "." in domain else domain
        soc = await discovery.discover_socrata(query=org, limit=8)
        for s in soc:
            candidates.append({"url": s.get("api_url", ""), "type": "socrata_dataset",
                               "title": s.get("title", ""), "source": "socrata", "score": 7})
        channels["socrata"] = bool(soc)
    except Exception:
        pass

    # dedupe + rank
    seen, ranked = set(), []
    for cd in sorted(candidates, key=lambda x: x.get("score", 0), reverse=True):
        u = cd.get("url", "")
        if u and u not in seen:
            seen.add(u)
            ranked.append(cd)

    return {
        "domain": domain,
        "found_bulk": bool(ranked),
        "candidates": ranked[:40],
        "channels_checked": list(channels.keys()) + ["homepage"],
        "recommendation": ("Bulk source(s) found — download instead of scraping the search."
                           if ranked else
                           "No obvious bulk download — scrape the search (sequential-ID if ASP.NET), "
                           "or check for a paid/FOIA bulk data request."),
    }


def _scan_page(html: str, page_url: str, base: str, candidates: list):
    """Find download links + bulk-data references on an HTML page."""
    low = (html or "").lower()
    # direct download links
    for m in re.finditer(r'href=["\']([^"\']+)["\']', html, re.I):
        href = m.group(1)
        hl = href.lower().split("?")[0]
        if any(hl.endswith(e) for e in _BULK_EXT):
            full = urljoin(page_url, href)
            # weight by nearby bulk wording (crude: whole-page signal)
            score = 6 + (2 if any(w in low for w in _BULK_WORDS) else 0)
            candidates.append({"url": full, "type": "download_link",
                               "source": "page_scan", "score": score})
    # anchor text mentioning bulk data → link to a bulk landing page
    for m in re.finditer(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', html, re.I | re.S):
        text = re.sub(r"<[^>]+>", " ", m.group(2)).strip().lower()
        if any(w in text for w in ("bulk", "download data", "data extract", "business list",
                                   "full data", "data file", "public records")):
            candidates.append({"url": urljoin(page_url, m.group(1)), "type": "bulk_landing",
                               "anchor": text[:50], "source": "anchor_text", "score": 5})
