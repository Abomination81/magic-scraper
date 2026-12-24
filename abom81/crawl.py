"""
Full-site crawl orchestrator — harvest an entire site, not one URL.
==================================================================
A breadth-first crawler built on the pieces we already have:

  • dedup      — frontier.BloomFilter so a URL is fetched at most once,
  • scope      — same registered-domain by default (frontier.registered_domain),
  • politeness — the sustain governor (robots.txt + adaptive per-domain delay),
  • fetch      — fetch.afetch (the full stealth ladder, concurrent via threads),
  • seed       — sitemap.xml expansion for breadth,
  • extract    — records per page via structured/selectorless, links via selectolax.

Returns the crawled pages, the union of extracted records, and a frontier summary.
Bounded by max_pages / max_depth / concurrency so it can't run away. No LLM.
"""

from __future__ import annotations

import asyncio
import re
from urllib.parse import urljoin

from abom81 import errors
from abom81.frontier import registered_domain


def _links(html: str, base: str) -> list[str]:
    out = []
    try:
        from selectolax.parser import HTMLParser
        for a in HTMLParser(html).css("a[href]"):
            href = a.attributes.get("href") or ""
            if href and not href.startswith(("javascript:", "mailto:", "tel:", "#")):
                out.append(urljoin(base, href.split("#")[0]))
    except Exception:
        for m in re.findall(r'href=["\']([^"\']+)', html):
            out.append(urljoin(base, m.split("#")[0]))
    return out


def _records(html: str, url: str) -> list:
    """Best-effort structured extraction for one page (schema.org → tables)."""
    try:
        from abom81 import structured
        s = structured.harvest(html, base_url=url)
        recs = s.get("json_ld") or s.get("microdata") or []
        if recs:
            return recs if isinstance(recs, list) else [recs]
    except Exception:
        pass
    try:
        from abom81 import selectorless
        r = selectorless.mine_records(html)
        return r.get("records", []) if r.get("count") else []
    except Exception:
        return []


async def _seed_sitemap(root: str, limit: int) -> list[str]:
    try:
        import httpx
        from abom81.util import default_headers
        async with httpx.AsyncClient(timeout=15, follow_redirects=True,
                                     headers=default_headers()) as c:
            r = await c.get(urljoin(root, "/sitemap.xml"))
            if r.status_code < 400:
                return re.findall(r"<loc>\s*([^<\s]+)", r.text)[:limit]
    except Exception:
        pass
    return []


async def crawl(start_url: str, max_pages: int = 100, max_depth: int = 3,
                concurrency: int = 6, same_domain: bool = True,
                use_sitemap: bool = True, extract: bool = True,
                url_pattern: str = "") -> dict:
    """
    Crawl from `start_url`. Returns {ok, pages_crawled, records, n_records, pages,
    frontier}. `url_pattern` (regex) restricts which URLs are followed/kept.
    """
    start_url = start_url if "://" in start_url else "https://" + start_url
    root_domain = registered_domain(start_url)
    seen: set[str] = set()          # exact dedup for one bounded crawl
    pat = re.compile(url_pattern) if url_pattern else None

    from abom81 import sustain, fetch as fetch_mod
    gov = sustain.governor()

    queue: list[tuple] = [(start_url, 0)]
    if use_sitemap:
        for u in await _seed_sitemap(start_url, max_pages):
            queue.append((u, 1))

    pages, records = [], []
    sem = asyncio.Semaphore(concurrency)

    def in_scope(u: str) -> bool:
        if same_domain and registered_domain(u) != root_domain:
            return False
        if pat and not pat.search(u):
            return False
        return u.startswith("http")

    async def visit(url, depth):
        async with sem:
            if not gov.allowed(url):
                return []
            res = await fetch_mod.afetch(url)
            if not res.ok():
                pages.append({"url": url, "ok": False, "status": res.status,
                              "protection": res.protection})
                return []
            recs = _records(res.html, url) if extract else []
            records.extend(recs)
            pages.append({"url": url, "ok": True, "status": res.status,
                          "engine": res.engine, "records": len(recs)})
            if depth >= max_depth:
                return []
            return [(u, depth + 1) for u in _links(res.html, url) if in_scope(u)]

    try:
        while queue and len(pages) < max_pages:
            batch = []
            while queue and len(batch) < concurrency and len(pages) + len(batch) < max_pages:
                url, depth = queue.pop(0)
                if url in seen or not in_scope(url):
                    continue
                seen.add(url)
                batch.append(visit(url, depth))
            if not batch:
                break
            for discovered in await asyncio.gather(*batch):
                for u, d in discovered:
                    if u not in seen:
                        queue.append((u, d))
    except Exception as e:
        return {**errors.from_exception(e, url=start_url), "pages_crawled": len(pages)}

    ok_pages = sum(1 for p in pages if p.get("ok"))
    return {"ok": True, "start_url": start_url, "domain": root_domain,
            "pages_crawled": len(pages), "pages_ok": ok_pages,
            "n_records": len(records),
            "records": records[:2000] if len(records) > 2000 else records,
            "truncated_in_response": len(records) > 2000,
            "pages": pages[:200],
            "frontier": {"queued_remaining": len(queue), "max_pages": max_pages,
                         "max_depth": max_depth}}
