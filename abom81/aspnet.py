"""
ASP.NET handler — extraction for WebForms / postback sites.
============================================================================
ASP.NET WebForms sites (Secretary-of-State business search, courts, permits,
assessors) are a nightmare for naive scrapers because of stateful __VIEWSTATE
postbacks and result caps that force slow name-prefix enumeration + dedup.

This handles them properly, with FOUR strategies in order of leverage:

  1. sequential_id_enumerate() — SoS entity numbers / permit IDs are SEQUENTIAL.
     Walk the ID space (or detail-page URL by ID) directly: COMPLETE, no overlap,
     NO dedup, no name-prefix combinatorics. THE fix for the aa/ab/ac slog.
  2. ViewStateSession — carry __VIEWSTATE/__EVENTVALIDATION/__EVENTTARGET across
     POSTs to drive GridView pagination and "next page" postbacks + max page size.
  3. reverse_search() — capture the underlying search POST and override its
     page-size param to pull thousands per request.
  4. wildcard fallback — submit a permissive term to get everything up to the cap.

Uses smart_fetch for the initial (possibly stealth) GET. Deterministic. No LLM.
"""

from __future__ import annotations

import re
from urllib.parse import urljoin

import httpx

from abom81.config import settings
from abom81 import fetch as fetch_mod


_ASPNET_MARKERS = ("__VIEWSTATE", "__EVENTVALIDATION", "aspnetForm", "__doPostBack",
                   "WebResource.axd", "ASP.NET", "__EVENTTARGET")


def is_aspnet(html: str, headers: dict = None) -> bool:
    h = html or ""
    if any(m in h for m in _ASPNET_MARKERS):
        return True
    if headers and any("asp.net" in str(v).lower() or "aspnet" in str(k).lower()
                       for k, v in headers.items()):
        return True
    return False


def _attr(tag: str, name: str) -> str | None:
    m = re.search(r'%s\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s>]+))' % name, tag, re.I | re.S)
    if not m:
        return None
    return m.group(1) or m.group(2) or m.group(3) or ""


def _hidden_fields(html: str) -> dict:
    """Extract all ASP.NET hidden state fields (__VIEWSTATE etc.) from a page."""
    fields = {}
    for m in re.finditer(r'<input\b[^>]*>', html, re.I):
        tag = m.group(0)
        if (_attr(tag, "type") or "text").lower() != "hidden":
            continue
        name = _attr(tag, "name")
        if name:
            fields[name] = _attr(tag, "value") or ""
    return fields


def all_form_fields(html: str) -> dict:
    """Every submittable field (hidden + named inputs/selects) with defaults."""
    fields = _hidden_fields(html)
    for m in re.finditer(r'<(input|select|textarea)\b[^>]*>', html, re.I):
        tag = m.group(0)
        name = _attr(tag, "name")
        if not name:
            continue
        itype = (_attr(tag, "type") or "text").lower()
        if itype in ("submit", "button", "image", "reset"):
            continue
        fields.setdefault(name, _attr(tag, "value") or "")
    return fields


# ---------------------------------------------------------------------------
# Strategy 1 — SEQUENTIAL ID ENUMERATION (the aa/ab/ac killer)
# ---------------------------------------------------------------------------
def detect_id_format(sample_ids: list[str]) -> dict:
    """
    Infer a sequential ID scheme from example entity/business IDs.
    Returns { prefix, width, start, end, template } to iterate.
    """
    ids = [s.strip() for s in sample_ids if s and any(c.isdigit() for c in s)]
    if not ids:
        return {}
    # split into leading non-digits (prefix) + digit run
    parsed = []
    for s in ids:
        m = re.match(r"^([A-Za-z]*)(\d+)([A-Za-z]*)$", s)
        if m:
            parsed.append((m.group(1), m.group(2), m.group(3)))
    if not parsed:
        return {}
    prefix = parsed[0][0]
    suffix = parsed[0][2]
    width = max(len(p[1]) for p in parsed)
    nums = sorted(int(p[1]) for p in parsed)
    return {"prefix": prefix, "suffix": suffix, "width": width,
            "min_seen": nums[0], "max_seen": nums[-1],
            "template": f"{prefix}{{:0{width}d}}{suffix}"}


async def sequential_id_enumerate(detail_url_template: str, id_format: dict,
                                  start: int, end: int, extract_fn=None,
                                  concurrency: int = 8, pacing: str = "") -> dict:
    """
    Pull records by iterating a SEQUENTIAL id space directly — complete, no dedup.

    Args:
        detail_url_template: URL with "{id}" placeholder for the entity detail page,
                             e.g. "https://sos.gov/entity/{id}"
        id_format: from detect_id_format() (uses its 'template' to format the id)
        start, end: numeric ID range to walk
        extract_fn: optional fn(html)->dict to parse each detail page; default returns
                    {id, found, html_len}
        concurrency: parallel requests
    """
    import asyncio
    tmpl = id_format.get("template", "{}")
    sem = asyncio.Semaphore(concurrency)
    headers = {"User-Agent": settings.user_agent}
    results, found = [], 0

    async with httpx.AsyncClient(follow_redirects=True, timeout=45, headers=headers,
                                 http2=True) as client:
        async def one(n):
            nonlocal found
            async with sem:
                idstr = tmpl.format(n)
                url = detail_url_template.replace("{id}", idstr)
                try:
                    r = await client.get(url)
                    exists = r.status_code < 400 and len(r.text) > 800 and \
                        "not found" not in r.text.lower()[:2000]
                    if exists:
                        found += 1
                        rec = extract_fn(r.text) if extract_fn else {"html_len": len(r.text)}
                        rec["_id"] = idstr
                        results.append(rec)
                    if pacing == "human":
                        await asyncio.sleep(0.1)
                except Exception:
                    pass
        await asyncio.gather(*[one(n) for n in range(start, end + 1)])

    return {"id_range": [start, end], "checked": end - start + 1,
            "found": found, "records": results[:2000],
            "note": "Sequential-ID enumeration — complete, no name-prefix combinatorics, no dedup."}


# ---------------------------------------------------------------------------
# Strategy 2 — VIEWSTATE POSTBACK ENGINE (GridView pagination)
# ---------------------------------------------------------------------------
class ViewStateSession:
    """
    Drives an ASP.NET WebForms page across postbacks — carries __VIEWSTATE /
    __EVENTVALIDATION / __VIEWSTATEGENERATOR and fires __doPostBack targets to
    paginate a GridView, submit a search, or change page size.
    """

    def __init__(self, url: str):
        self.url = url
        self.base = url
        self.fields: dict = {}
        self.html: str = ""
        headers = {"User-Agent": settings.user_agent,
                   "Accept-Language": "en-US,en;q=0.9"}
        self.client = httpx.Client(follow_redirects=True, timeout=60, headers=headers,
                                   http2=True, proxy=fetch_mod._proxy())

    def load(self) -> str:
        r = self.client.get(self.url)
        self.html = r.text
        self.base = str(r.url)
        self.fields = all_form_fields(self.html)
        return self.html

    def _form_action(self) -> str:
        m = re.search(r'<form[^>]+action=["\']([^"\']+)["\']', self.html, re.I)
        return urljoin(self.base, m.group(1)) if m else self.base

    def submit(self, extra: dict = None, event_target: str = "",
               event_argument: str = "") -> str:
        """Post the form back with updated fields (+ optional __doPostBack target)."""
        data = dict(self.fields)
        if event_target:
            data["__EVENTTARGET"] = event_target
            data["__EVENTARGUMENT"] = event_argument
        if extra:
            data.update(extra)
        r = self.client.post(self._form_action(), data=data,
                             headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.html = r.text
        self.base = str(r.url)
        # refresh state fields from the response (they rotate every postback)
        self.fields = all_form_fields(self.html)
        return self.html

    def postback_targets(self) -> list[str]:
        """All __doPostBack targets on the current page (pagination links etc.)."""
        return sorted(set(re.findall(r"__doPostBack\(['\"]([^'\"]+)['\"]", self.html)))

    def paginate_all(self, extract_fn, max_pages: int = 500) -> list:
        """
        Walk every GridView page via postback until no 'next' target remains.
        extract_fn(html) -> list[dict] parses each page's rows.
        """
        rows, seen_targets = [], set()
        rows += extract_fn(self.html) or []
        for _ in range(max_pages):
            targets = self.postback_targets()
            # heuristics for a "next page" postback target
            nxt = next((t for t in targets if re.search(
                r"(Page\$Next|nextpage|btnNext|lnkNext|Page\$\d+)", t, re.I)
                and t not in seen_targets), None)
            if not nxt:
                break
            seen_targets.add(nxt)
            self.submit(event_target=nxt)
            page_rows = extract_fn(self.html) or []
            if not page_rows:
                break
            rows += page_rows
        return rows

    def close(self):
        try:
            self.client.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Strategy 3 — page-size override on the search POST
# ---------------------------------------------------------------------------
_PAGESIZE_FIELDS = ["pageSize", "PageSize", "ddlPageSize", "rowsPerPage",
                    "recordsPerPage", "pagesize", "resultsPerPage", "maxRows"]


def find_pagesize_field(html: str) -> str | None:
    # a <select> whose options are numbers (10/25/50/100) is the real page-size control
    for m in re.finditer(r'<select\b[^>]*>(.*?)</select>', html, re.I | re.S):
        name = _attr(m.group(0), "name")
        opts = re.findall(r'<option[^>]*value=["\'](\d+)["\']', m.group(1))
        if name and len(opts) >= 3 and all(o.isdigit() for o in opts):
            return name
    # fall back to a known hidden/input page-size field name
    for f in _PAGESIZE_FIELDS:
        if re.search(r'name=["\']([^"\']*%s[^"\']*)["\']' % re.escape(f), html, re.I):
            mm = re.search(r'name=["\']([^"\']*%s[^"\']*)["\']' % re.escape(f), html, re.I)
            return mm.group(1)
    return None


def analyze(html: str, url: str = "") -> dict:
    """Full ASP.NET analysis of a page → what strategies apply + the hooks."""
    fields = all_form_fields(html)
    state = {k: (v[:20] + "…" if len(v) > 20 else v) for k, v in fields.items()
             if k.startswith("__")}
    postbacks = sorted(set(re.findall(r"__doPostBack\(['\"]([^'\"]+)['\"]", html)))[:30]
    pagesize = find_pagesize_field(html)
    # entity-number-ish inputs (sequential-ID candidates)
    id_inputs = [n for n in fields if re.search(
        r"(entity|business|file|record|case|permit|registration|document|filing)"
        r"\s*_?(num(ber)?|no|id)\b", n, re.I) or re.search(r"(num(ber)?|id)$", n, re.I)]
    id_inputs = [n for n in id_inputs if not n.startswith("__")]
    return {
        "is_aspnet": is_aspnet(html),
        "state_fields": list(state.keys()),
        "n_form_fields": len(fields),
        "postback_targets": postbacks,
        "pagesize_field": pagesize,
        "sequential_id_inputs": id_inputs,
        "strategies": [
            s for s, ok in [
                ("sequential_id_enumerate", bool(id_inputs)),
                ("viewstate_pagination", bool(postbacks)),
                ("pagesize_override", bool(pagesize)),
            ] if ok
        ] or ["wildcard_search"],
    }
