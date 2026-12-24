"""
Source-map reconstructor — recover a site's original code (and its data model).
==============================================================================
When a site ships JavaScript source maps (`.js.map`, or a `//# sourceMappingURL`
comment), you can reconstruct the ORIGINAL TypeScript/JS — which reveals API base
URLs, GraphQL query strings, endpoint paths, field/column names, and the data
model. A recon multiplier: it hands you the targets for every other extraction
vector (embedded state, GraphQL, REST) without guessing.

Deterministic. No LLM. (Mirrors unwebpack-sourcemap / sourcemapper.)
"""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlparse

import httpx

from abom81.config import settings

_H = {"User-Agent": settings.user_agent}
_T = settings.recon_timeout_sec

# patterns worth surfacing from recovered source
_MINE = {
    "api_endpoints": r'["\'`]((?:https?:)?/[A-Za-z0-9_\-./]*?/(?:api|rest|graphql|v\d)/[A-Za-z0-9_\-./?=&{}:]*)["\'`]',
    "graphql_ops": r'(query|mutation|subscription)\s+([A-Za-z0-9_]+)\s*[\({]',
    "gql_templates": r'gql`([^`]{20,400})`',
    "base_urls": r'(?:baseURL|apiUrl|API_URL|endpoint|apiBase|BASE_URL)\s*[:=]\s*["\'`]([^"\'`]{4,200})["\'`]',
    "env_urls": r'["\'`](https?://[A-Za-z0-9_\-.]+\.[a-z]{2,}(?:/[A-Za-z0-9_\-./]*)?)["\'`]',
}


async def reconstruct(page_url: str, max_maps: int = 30) -> dict:
    """
    Find + fetch source maps referenced by a page's scripts, extract the original
    sources, and mine them for API URLs / GraphQL / field names / the data model.
    """
    parsed = urlparse(page_url if "://" in page_url else "https://" + page_url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    result = {"page": page_url, "maps_found": 0, "sources_recovered": 0,
              "findings": {k: [] for k in _MINE}, "source_files": []}

    async with httpx.AsyncClient(follow_redirects=True, timeout=_T, headers=_H) as c:
        try:
            html = (await c.get(page_url if "://" in page_url else "https://" + page_url)).text
        except Exception as e:
            return {"error": f"fetch failed: {e}"}

        # collect script srcs
        scripts = re.findall(r'<script[^>]+src=["\']([^"\']+)["\']', html, re.I)
        script_urls = [urljoin(base, s) for s in scripts][:max_maps]

        map_urls = []
        for su in script_urls:
            try:
                js = (await c.get(su)).text
            except Exception:
                continue
            # explicit sourceMappingURL comment
            m = re.search(r'//#\s*sourceMappingURL=(\S+)', js)
            if m:
                map_urls.append(urljoin(su, m.group(1)))
            else:
                # guess the conventional .map location
                map_urls.append(su + ".map")

        seen = set()
        for mu in map_urls:
            if mu in seen or mu.startswith("data:"):
                continue
            seen.add(mu)
            try:
                r = await c.get(mu)
                if r.status_code >= 400:
                    continue
                sm = r.json()
            except Exception:
                continue
            if "sourcesContent" not in sm:
                continue
            result["maps_found"] += 1
            names = sm.get("sources", [])
            for i, src in enumerate(sm.get("sourcesContent", [])):
                if not src:
                    continue
                result["sources_recovered"] += 1
                if len(result["source_files"]) < 200:
                    result["source_files"].append(names[i] if i < len(names) else f"src_{i}")
                _mine_source(src, result["findings"])

    # dedupe + trim findings
    for k in result["findings"]:
        result["findings"][k] = list(dict.fromkeys(result["findings"][k]))[:80]
    return result


def _mine_source(src: str, findings: dict):
    for key, pat in _MINE.items():
        for m in re.findall(pat, src):
            val = m if isinstance(m, str) else (m[1] if len(m) > 1 else m[0])
            if key == "graphql_ops" and isinstance(m, tuple):
                val = f"{m[0]} {m[1]}"
            if val and len(str(val)) < 400:
                findings[key].append(val)
