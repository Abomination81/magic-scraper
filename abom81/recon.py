"""
Recon — server-side site scouting. No browser extension required.
=================================================================
Fetches a URL with httpx and extracts the same class of intelligence the
Chrome extension gathers: tables, forms, candidate API endpoints, anti-bot
signals, tech stack, pagination hints, downloads.

Deterministic and LLM-free. The driving AI reasons over the returned intel.

Note: this is a *lightweight* recon (single HTTP GET, no JS execution). For
JS-heavy or anti-bot-protected sites it will detect the protection and say so —
the AI can then plan a browser-based strategy. Deep interactive scouting stays
with the Chrome extension / Playwright Scout.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse, urljoin

import httpx
from bs4 import BeautifulSoup

from abom81.config import settings


# Signatures for detecting site protection / platform from headers + body.
_ANTIBOT_HEADER_SIGNS = {
    "cloudflare": ["cf-ray", "cf-cache-status", "__cf_bm"],
    "datadome": ["x-datadome", "datadome"],
    "akamai": ["akamai", "x-akamai"],
    "perimeterx": ["x-px", "_px"],
    "incapsula": ["incap_ses", "visid_incap"],
}
_CAPTCHA_BODY_SIGNS = {
    "recaptcha_v3": ["grecaptcha.execute", "recaptcha/enterprise"],
    "recaptcha_v2": ["g-recaptcha", "recaptcha/api.js"],
    "hcaptcha": ["hcaptcha.com", "h-captcha"],
    "turnstile": ["challenges.cloudflare.com/turnstile", "cf-turnstile"],
}
_TECH_BODY_SIGNS = {
    "react": ["__NEXT_DATA__", "data-reactroot", "react-dom"],
    "next.js": ["/_next/static", "__NEXT_DATA__"],
    "angular": ["ng-version", "ng-app"],
    "vue": ["data-v-", "__vue__"],
    "aspnet": ["__VIEWSTATE", "__EVENTVALIDATION", "aspnetForm"],
    "wordpress": ["wp-content", "wp-json"],
    "drupal": ["drupal-settings-json", "/sites/default/files"],
    "arcgis": ["FeatureServer", "MapServer", "arcgis"],
    "socrata": ["/resource/", "socrata"],
}


async def scout(url: str) -> dict:
    """
    Fetch `url` and extract site intelligence. Returns a dict ready to feed
    into planner.planning_context(intel=...).
    """
    parsed = urlparse(url if "://" in url else "https://" + url)
    domain = parsed.netloc.lower()
    base = f"{parsed.scheme}://{parsed.netloc}"

    result = {
        "url": url,
        "domain": domain,
        "reachable": False,
        "status_code": None,
        "page_title": "",
        "tech_stack": [],
        "platform": "unknown",
        "anti_bot": "none",
        "captcha_type": "none",
        "api_endpoints": [],
        "tables": [],
        "forms": [],
        "download_links": [],
        "data_fields": [],
        "pagination_hint": "unknown",
        "has_downloads": False,
        "has_pdfs": False,
        "notes": [],
    }

    headers = {"User-Agent": settings.user_agent,
               "Accept": "text/html,application/xhtml+xml,application/json,*/*"}
    try:
        async with httpx.AsyncClient(follow_redirects=True,
                                     timeout=settings.recon_timeout_sec,
                                     headers=headers) as client:
            resp = await client.get(url if "://" in url else "https://" + url)
    except Exception as e:
        result["notes"].append(f"Fetch failed: {type(e).__name__}: {e}")
        return result

    result["reachable"] = True
    result["status_code"] = resp.status_code
    body = resp.text[: settings.max_html_bytes]
    lower = body.lower()

    # --- Anti-bot from headers + status ---
    hdr_blob = " ".join(f"{k}:{v}" for k, v in resp.headers.items()).lower()
    for name, signs in _ANTIBOT_HEADER_SIGNS.items():
        if any(s in hdr_blob for s in signs):
            result["anti_bot"] = name
            break
    if resp.status_code in (403, 429, 503) and result["anti_bot"] == "none":
        result["anti_bot"] = "unknown"
        result["notes"].append(f"HTTP {resp.status_code} — likely bot-blocked; a browser strategy may be needed.")

    # --- CAPTCHA from body ---
    for name, signs in _CAPTCHA_BODY_SIGNS.items():
        if any(s in lower for s in signs):
            result["captcha_type"] = name
            break

    # --- Tech / platform ---
    for tech, signs in _TECH_BODY_SIGNS.items():
        if any(s.lower() in lower for s in signs):
            result["tech_stack"].append(tech)
    server_hdr = resp.headers.get("server", "")
    powered = resp.headers.get("x-powered-by", "")
    if server_hdr:
        result["tech_stack"].append(f"server:{server_hdr}")
    if powered:
        result["tech_stack"].append(f"x-powered-by:{powered}")
    result["platform"] = _infer_platform(url, result["tech_stack"])

    # If the response itself is JSON, it's very likely an API endpoint
    ctype = resp.headers.get("content-type", "")
    if "json" in ctype:
        result["api_endpoints"].append({"url": str(resp.url), "method": "GET", "params": {}})
        result["notes"].append("URL returned JSON directly — treat as an API endpoint.")
        # Try to surface field names from the JSON keys
        result["data_fields"] = _json_field_names(body)
        return result

    # --- Parse HTML ---
    try:
        soup = BeautifulSoup(body, "lxml")
    except Exception:
        soup = BeautifulSoup(body, "html.parser")

    if soup.title and soup.title.string:
        result["page_title"] = soup.title.string.strip()[:200]

    # Tables + their headers → candidate data fields
    for i, table in enumerate(soup.find_all("table")[:20]):
        headers_ = [th.get_text(strip=True) for th in table.find_all("th")]
        headers_ = [h for h in headers_ if h][:40]
        rows = table.find_all("tr")
        if headers_ or len(rows) > 2:
            result["tables"].append({"index": i, "headers": headers_, "row_count": len(rows)})
            result["data_fields"].extend(headers_)

    # Forms + input names → candidate fields / search params
    for i, form in enumerate(soup.find_all("form")[:20]):
        inputs = []
        for inp in form.find_all(["input", "select", "textarea"]):
            itype = (inp.get("type") or inp.name or "text").lower()
            iname = inp.get("name") or ""
            if itype in ("hidden", "submit", "button", "reset"):
                continue
            if iname and not any(x in iname.lower() for x in
                                 ("viewstate", "eventvalidation", "csrf", "token", "__")):
                inputs.append({"name": iname, "type": itype})
        result["forms"].append({
            "index": i,
            "action": form.get("action") or "",
            "method": (form.get("method") or "GET").upper(),
            "inputs": inputs,
        })

    # Candidate API endpoints from scripts, links, fetch/XHR patterns
    result["api_endpoints"].extend(_extract_api_endpoints(body, base))

    # Downloads
    for a in soup.find_all("a", href=True):
        href = a["href"]
        low = href.lower()
        if any(low.endswith(ext) or ext + "?" in low for ext in
               (".csv", ".xlsx", ".xls", ".json", ".pdf", ".zip", ".geojson")):
            full = urljoin(base, href)
            result["download_links"].append(full)
            if low.endswith(".pdf") or ".pdf?" in low:
                result["has_pdfs"] = True
    if result["download_links"]:
        result["has_downloads"] = True
        result["download_links"] = list(dict.fromkeys(result["download_links"]))[:50]

    # Pagination hints
    result["pagination_hint"] = _detect_pagination(soup, body)

    # dedupe fields
    result["data_fields"] = list(dict.fromkeys(f for f in result["data_fields"] if f))[:100]
    result["tech_stack"] = list(dict.fromkeys(result["tech_stack"]))
    return result


def _infer_platform(url: str, tech_stack: list[str]) -> str:
    u = url.lower()
    if "/resource/" in u and ".json" in u:
        return "socrata"
    if "/featureserver/" in u or "/mapserver/" in u:
        return "arcgis"
    for t in ("socrata", "arcgis", "aspnet", "react", "angular", "wordpress", "drupal"):
        if t in tech_stack:
            return t
    if any("next.js" in t for t in tech_stack):
        return "react"
    return "unknown"


def _extract_api_endpoints(body: str, base: str) -> list[dict]:
    """Heuristically pull likely API URLs out of inline JS/HTML."""
    found: set[str] = set()
    patterns = [
        r'["\'](/[^"\']*?/api/[^"\']*?)["\']',
        r'["\'](/[^"\']*?/resource/[^"\']*?\.json[^"\']*?)["\']',
        r'["\'](/[^"\']*?FeatureServer[^"\']*?)["\']',
        r'["\'](/[^"\']*?MapServer[^"\']*?)["\']',
        r'["\'](https?://[^"\']*?/api/[^"\']*?)["\']',
        r'fetch\(\s*["\']([^"\']+)["\']',
        r'axios\.[a-z]+\(\s*["\']([^"\']+)["\']',
    ]
    for pat in patterns:
        for m in re.findall(pat, body, flags=re.IGNORECASE):
            u = m if m.startswith("http") else urljoin(base, m)
            if len(u) < 400:
                found.add(u)
    return [{"url": u, "method": "GET", "params": {}} for u in list(found)[:40]]


def _detect_pagination(soup, body: str) -> str:
    low = body.lower()
    if any(k in low for k in ("$offset", "resultoffset", "&offset=", "?offset=")):
        return "offset"
    if any(k in low for k in ("cursor=", "next_cursor", "after=")):
        return "cursor"
    if soup.find(attrs={"rel": "next"}) or "page=" in low or "pagenum" in low:
        return "page"
    if any(k in low for k in ("infinite-scroll", "infinitescroll", "data-infinite")):
        return "infinite_scroll"
    return "unknown"


def _json_field_names(body: str) -> list[str]:
    """Best-effort field extraction from a JSON response body."""
    import json
    try:
        data = json.loads(body)
    except Exception:
        return []
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return list(data[0].keys())[:100]
    if isinstance(data, dict):
        # Common wrapper shapes: {features:[{attributes|properties:{...}}]}
        for key in ("features", "results", "data", "records", "items"):
            v = data.get(key)
            if isinstance(v, list) and v and isinstance(v[0], dict):
                first = v[0]
                for sub in ("attributes", "properties"):
                    if isinstance(first.get(sub), dict):
                        return list(first[sub].keys())[:100]
                return list(first.keys())[:100]
        return list(data.keys())[:100]
    return []
