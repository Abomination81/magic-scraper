"""
Pagination — size a request as large as the server allows, then walk every page.
================================================================================
Two halves of the same problem, in one module:

  SIZING — get more per request:
    • probe_override_params() — inject every known page-size param (even ones the
      site's UI never uses) and report which the server honors.
    • max_page_size()         — binary-search the true server ceiling, detecting
      silent caps (server clamps instead of erroring).
    • find_size_param()       — which query param controls page size.
    • scan_js_for_endpoints() — mine API endpoints out of JS bundles (internal
      endpoints that never fire during a normal browse).

  WALKING — auto-detect the mechanism and pull all pages:
    • detect()   — classify: offset / page / cursor / link_header (RFC 5988) /
      next_url / graphql / html_next / aspnet / none.
    • paginate() — drive it to exhaustion, extracting records from each page.

Deterministic. No LLM.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse, parse_qs, urljoin

import httpx

from abom81 import errors
from abom81.config import settings
from abom81.util import (load_json, extract_records, default_headers,
                         json_headers, SIZE_PARAMS)

_MAX_TRY = 100_000                       # binary-search upper bound for page size
_OFFSET_PARAMS = ("$offset", "offset", "start", "skip", "from")
_PAGE_PARAMS = ("page", "pagenum", "pageNumber", "p", "pg")
_CURSOR_KEYS = ("next_cursor", "nextCursor", "cursor", "next_token", "nextToken",
                "after", "scroll_id")


# ═══════════════════════════════════════════════════════════════════════════
# SIZING — how many records can one request return?
# ═══════════════════════════════════════════════════════════════════════════
async def find_size_param(url: str, client: httpx.AsyncClient) -> str | None:
    """Detect which query param changes the number of returned records."""
    honored = await probe_override_params(url, client)
    return honored[0]["param"] if honored else None


async def probe_override_params(url: str, client: httpx.AsyncClient) -> list[dict]:
    """
    Try INJECTING every common page-size parameter — including ones the site's UI
    never uses — and report which the server actually honors. This is how you find
    a `$limit`/`per_page`/`pageSize` override on an endpoint whose visible UI is
    hardcoded to 10/25 rows. Returns one entry per param that changed the row count.
    """
    parsed = urlparse(url)
    base = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    base_params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
    present = {k.lower() for k in base_params}

    try:
        b0 = extract_records(load_json((await client.get(base, params=base_params)).text))
        baseline = len(b0) if b0 is not None else None
    except Exception:
        baseline = None

    honored = []
    for p in SIZE_PARAMS:
        try:
            small = extract_records(load_json((await client.get(base, params={**base_params, p: 3})).text))
            big = extract_records(load_json((await client.get(base, params={**base_params, p: 60})).text))
            if small is None or big is None:
                continue
            if len(big) > len(small) and len(small) <= 6:
                honored.append({
                    "param": p,
                    "present_in_url": p.lower() in present,
                    "returned_small": len(small),
                    "returned_big": len(big),
                    "baseline_default": baseline,
                    "note": ("override the UI never exposes" if p.lower() not in present
                             else "already in URL"),
                })
        except Exception:
            continue
    honored.sort(key=lambda h: (h["present_in_url"], h["returned_big"]), reverse=True)
    return honored


async def max_page_size(url: str, size_param: str | None = None) -> dict:
    """
    Binary-search the server's true max page size for `url`. Detects silent caps
    (server returns fewer rows than requested → that's the ceiling).
    Returns {size_param, max_size, capped, requests_saved_vs_100, probes}.
    """
    parsed = urlparse(url)
    base = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    base_params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
    probes = []

    async with httpx.AsyncClient(follow_redirects=True, timeout=settings.recon_timeout_sec,
                                 headers=json_headers()) as client:
        override_params = await probe_override_params(url, client)
        if not size_param:
            size_param = override_params[0]["param"] if override_params else None
        if not size_param:
            return {"size_param": None, "max_size": None,
                    "override_params": override_params,
                    "note": "no page-size parameter detected"}

        async def count_at(size):
            try:
                r = await client.get(base, params={**base_params, size_param: size})
                recs = extract_records(load_json(r.text))
                n = len(recs) if recs is not None else None
                probes.append({"requested": size, "returned": n, "status": r.status_code})
                return n
            except Exception as e:
                probes.append({"requested": size, "error": str(e)[:60]})
                return None

        lo, hi = 100, _MAX_TRY
        best = 100
        big = await count_at(hi)
        if big is not None and big >= hi:
            best, capped = hi, False       # honored the max we tried → effectively uncapped
        else:
            capped = True
            while lo <= hi:
                mid = (lo + hi) // 2
                n = await count_at(mid)
                if n is None:
                    hi = mid - 1
                elif n >= mid:             # honored → try larger
                    best, lo = mid, mid + 1
                else:                      # clamped → real ceiling is n
                    best, hi = max(best, n), mid - 1

    saved = round(best / 100, 1) if best else 1.0
    return {
        "size_param": size_param,
        "max_size": best,
        "capped": capped,
        "requests_saved_vs_100": f"{saved}x fewer requests",
        "probes": probes[:12],
        "pagination_hint": {"limit_param": size_param, "page_size": best, "type": "offset"},
    }


# ---------------------------------------------------------------------------
# JS bundle endpoint scanner — find internal APIs that never fired
# ---------------------------------------------------------------------------
_ENDPOINT_PATTERNS = (
    r'["\'`](/[A-Za-z0-9_\-./]*?/api/[A-Za-z0-9_\-./?=&{}:]*)["\'`]',
    r'["\'`](/[A-Za-z0-9_\-./]*?/rest/[A-Za-z0-9_\-./?=&{}:]*)["\'`]',
    r'["\'`](/[A-Za-z0-9_\-./]*?/graphql[A-Za-z0-9_\-./?=&{}:]*)["\'`]',
    r'["\'`](/[A-Za-z0-9_\-./]*?/resource/[A-Za-z0-9_\-./]*?\.json[^"\'`]*)["\'`]',
    r'["\'`](/[A-Za-z0-9_\-./]*?FeatureServer[A-Za-z0-9_\-./?=&{}:]*)["\'`]',
    r'["\'`](https?://[A-Za-z0-9_\-.]+/[A-Za-z0-9_\-./]*?/api/[A-Za-z0-9_\-./?=&{}:]*)["\'`]',
    r'(?:fetch|axios(?:\.\w+)?|\.get|\.post|url\s*[:=])\s*["\'`]([^"\'`]{4,200})["\'`]',
    r'(?:baseURL|endpoint|apiUrl|API_URL|apiBase)\s*[:=]\s*["\'`]([^"\'`]{4,200})["\'`]',
)
_ASSET_EXTS = (".png", ".jpg", ".svg", ".css", ".woff", ".woff2", ".gif", ".ico")
_API_MARKERS = ("/api/", "/rest/", "/graphql", "/resource/", "featureserver")


async def scan_js_for_endpoints(page_url: str, max_scripts: int = 40) -> dict:
    """
    Fetch a page, find its <script src> bundles, and mine them for API endpoint
    URLs — catching internal endpoints referenced in code that never fire during
    a normal browse. Returns candidate endpoints + which script each came from.
    """
    from bs4 import BeautifulSoup

    full_url = page_url if "://" in page_url else "https://" + page_url
    parsed = urlparse(full_url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    found: dict[str, list[str]] = {}
    script_urls: list[str] = []

    async with httpx.AsyncClient(follow_redirects=True, timeout=settings.recon_timeout_sec,
                                 headers=default_headers()) as client:
        try:
            html = (await client.get(full_url)).text
        except Exception as e:
            return {"error": f"fetch failed: {e}", "endpoints": []}

        soup = BeautifulSoup(html, "html.parser")
        _mine_text(html, "inline", found, base)
        for s in soup.find_all("script", src=True)[:max_scripts]:
            script_urls.append(urljoin(base, s["src"]))
        for su in script_urls:
            try:
                _mine_text((await client.get(su)).text, su.split("/")[-1][:40], found, base)
            except Exception:
                continue

    ranked = sorted(({ep: sorted(set(srcs)) for ep, srcs in found.items()}).items(),
                    key=lambda kv: (("/api/" in kv[0] or "/rest/" in kv[0]), len(kv[0])), reverse=True)
    return {
        "page": page_url,
        "scripts_scanned": len(script_urls) + 1,
        "endpoint_count": len(ranked),
        "endpoints": [{"url": ep, "sources": srcs} for ep, srcs in ranked[:80]],
    }


def _mine_text(text: str, source: str, found: dict, base: str):
    for pat in _ENDPOINT_PATTERNS:
        for m in re.findall(pat, text, flags=re.IGNORECASE):
            u = m if m.startswith("http") else (urljoin(base, m) if m.startswith("/") else m)
            low = u.lower()
            if any(low.endswith(ext) for ext in _ASSET_EXTS):
                continue
            is_api = low.startswith("http") and (any(k in low for k in _API_MARKERS) or low.endswith(".json"))
            if not is_api and not any(k in low for k in _API_MARKERS):
                continue
            if 6 < len(u) < 300:
                found.setdefault(u, []).append(source)


# ═══════════════════════════════════════════════════════════════════════════
# WALKING — detect the mechanism and pull every page
# ═══════════════════════════════════════════════════════════════════════════
def detect(first_url: str, resp: httpx.Response) -> dict:
    """Classify the pagination mechanism from the first URL + response."""
    ct = resp.headers.get("content-type", "")
    qs = {k.lower() for k in parse_qs(urlparse(first_url).query)}

    link = resp.headers.get("Link", "")
    if 'rel="next"' in link or "rel=next" in link:
        return {"type": "link_header"}

    if "json" in ct:
        data = load_json(resp.text)
        if isinstance(data, dict):
            for path in (("links", "next"), ("next",), ("meta", "next"), ("paging", "next")):
                v = data
                for p in path:
                    v = v.get(p) if isinstance(v, dict) else None
                if isinstance(v, str) and v.startswith("http"):
                    return {"type": "next_url", "path": path}
            for ck in _CURSOR_KEYS:
                if _deep_find(data, ck):
                    return {"type": "cursor", "cursor_key": ck}
            if _deep_find(data, "endCursor") is not None:
                return {"type": "graphql"}
        for p in _OFFSET_PARAMS:
            if p.lower() in qs:
                return {"type": "offset", "param": p}
        for p in _PAGE_PARAMS:
            if p.lower() in qs:
                return {"type": "page", "param": p}
        return {"type": "offset",
                "param": "$offset" if "/resource/" in first_url else "offset"}

    html = resp.text
    if "__doPostBack" in html and "__VIEWSTATE" in html:
        return {"type": "aspnet"}
    if re.search(r'rel=["\']next["\']', html) or re.search(r'class=["\'][^"\']*next', html, re.I):
        return {"type": "html_next"}
    return {"type": "none"}


def _inject_session(url: str, headers: dict) -> dict:
    """Session economy: if a browser already earned this domain's clearance, replay
    the cookie (and the matching UA) so the HTTP harvest inherits that trust instead
    of arriving as a fresh, suspicious client."""
    try:
        from abom81 import cookiejar
        rec = cookiejar.get(url)
        if rec and rec.get("cookies"):
            jar = "; ".join(f"{k}={v}" for k, v in rec["cookies"].items())
            if jar:
                prior = headers.get("Cookie")
                headers["Cookie"] = f"{prior}; {jar}" if prior else jar
            if rec.get("ua"):
                headers["User-Agent"] = rec["ua"]      # keep UA coherent with the cookie
    except Exception:
        pass
    return headers


def paginate(url: str, page_size: int = 1000, max_pages: int = 1000,
             max_records: int = 0, headers: dict = None) -> dict:
    """
    Auto-detect and fully paginate `url`. Returns {mechanism, records, n, pages}.
    Handles JSON APIs (offset / page / cursor / link_header / next_url) and simple
    HTML next-links. ASP.NET postback grids are detected and delegated to the
    aspnet handler rather than walked here.
    """
    from abom81 import cost
    _meter = cost.current()
    headers = headers or json_headers()
    headers = _inject_session(url, dict(headers))   # replay banked clearance if any
    rows, pages = [], 0
    stopped = "exhausted"
    with httpx.Client(follow_redirects=True, timeout=60, headers=headers, http2=True) as c:
        try:
            first = c.get(url)
            _meter.add_http(1)
        except Exception as e:
            return errors.from_exception(e, url=url, stage="first_fetch")
        first_err = errors.from_status(first.status_code, url)
        if first_err:
            return {**first_err, "mechanism": None}

        mech = detect(url, first)
        mtype = mech["type"]
        if mtype == "aspnet":
            return errors.error("unsupported", "ASP.NET postback grid — walk it with "
                                "aspnet.ViewStateSession.paginate_all().", mechanism="aspnet")

        parsed = urlparse(url)
        base = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        size_in_url = next((s for s in SIZE_PARAMS if s.lower() in {k.lower() for k in params}), None)

        def add(resp):
            is_json = "json" in resp.headers.get("content-type", "")
            batch = extract_records(load_json(resp.text), unwrap=True) if is_json else _html_rows(resp.text)
            batch = batch or []
            rows.extend(batch)
            return batch

        add(first)
        pages, cur_resp, offset = 1, first, page_size
        while pages < max_pages and (not max_records or len(rows) < max_records):
            try:
                if mtype == "offset":
                    p = {**params, mech["param"]: offset}
                    if size_in_url:
                        p[size_in_url] = page_size
                    r = c.get(base, params=p)
                    offset += page_size
                elif mtype == "page":
                    r = c.get(base, params={**params, mech["param"]: pages + 1})
                elif mtype in ("next_url", "link_header"):
                    nxt = _next_link(cur_resp, mtype, mech)
                    if not nxt:
                        break
                    r = c.get(nxt)
                elif mtype == "cursor":
                    tok = _deep_find(load_json(cur_resp.text), mech["cursor_key"])
                    if not tok:
                        break
                    r = c.get(base, params={**params, mech["cursor_key"]: tok})
                elif mtype == "html_next":
                    nxt = _html_next_url(cur_resp.text, str(cur_resp.url))
                    if not nxt:
                        break
                    r = c.get(nxt)
                else:
                    break
            except Exception as e:
                stopped = f"{errors.classify(e)[0]}_after_{pages}_pages"
                break

            _meter.add_http(1)
            if r.status_code >= 400:
                stopped = f"http_{r.status_code}_after_{pages}_pages"
                break
            batch = add(r)
            cur_resp, pages = r, pages + 1
            if not batch:
                stopped = "empty_page"
                break
        if pages >= max_pages:
            stopped = "max_pages"

    if max_records:
        rows = rows[:max_records]
    return {"ok": True, "mechanism": mtype,
            "records": rows[:2000] if len(rows) > 2000 else rows,
            "n": len(rows), "pages": pages, "stopped": stopped,
            "truncated_in_response": len(rows) > 2000,
            "note": f"Paginated ({mtype}) — {len(rows)} records across {pages} pages ({stopped})."}


def _deep_find(o, key, depth=0):
    if depth > 8:
        return None
    if isinstance(o, dict):
        if key in o and o[key] not in (None, ""):
            return o[key]
        for v in o.values():
            r = _deep_find(v, key, depth + 1)
            if r is not None:
                return r
    elif isinstance(o, list):
        for v in o[:5]:
            r = _deep_find(v, key, depth + 1)
            if r is not None:
                return r
    return None


def _next_link(resp, mtype, mech):
    if mtype == "link_header":
        m = re.search(r'<([^>]+)>\s*;\s*rel="?next"?', resp.headers.get("Link", ""))
        return m.group(1) if m else None
    v = load_json(resp.text)
    for p in mech.get("path", ("next",)):
        v = v.get(p) if isinstance(v, dict) else None
    return v if isinstance(v, str) and v.startswith("http") else None


def _html_rows(html):
    try:
        from selectolax.parser import HTMLParser
        table = HTMLParser(html).css_first("table")
        if not table:
            return []
        headers = [th.text(strip=True) for th in table.css("th")]
        out = []
        for tr in table.css("tr"):
            cells = [td.text(strip=True) for td in tr.css("td")]
            if cells:
                out.append(dict(zip(headers, cells)) if len(headers) == len(cells)
                           else {f"c{i}": v for i, v in enumerate(cells)})
        return [r for r in out if any(r.values())]
    except Exception:
        return []


def _html_next_url(html, base_url):
    m = (re.search(r'<a[^>]+rel=["\']next["\'][^>]*href=["\']([^"\']+)', html, re.I) or
         re.search(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*rel=["\']next["\']', html, re.I) or
         re.search(r'<a[^>]+class=["\'][^"\']*\bnext\b[^"\']*["\'][^>]*href=["\']([^"\']+)', html, re.I))
    return urljoin(base_url, m.group(1)) if m else None
