"""
Standard brick set — every existing capability, registered as a recipe brick.
=============================================================================
This wires the toolbox's modules (old techniques and new) into the brick registry
so recipes can compose them. Bricks stay thin — the real logic lives in the modules
(`fetch`, `pagination`, `fastapi_harvest`, `selectorless`, `embedded`, `refine`,
`export`, `session`, `stealth`, …). Adding a capability to the recipe book = one
`register(...)` call here. Deterministic. No LLM.
"""

from __future__ import annotations

import importlib.util as _u

from abom81.bricks import register, Context


def _have(mod: str) -> bool:
    try:
        return _u.find_spec(mod) is not None
    except Exception:
        return False


# ═══════════════════════════════════════════════════════════════════════════
# ANTIBOT — "what's guarding it?"  (set up how fetch bricks reach the site)
# ═══════════════════════════════════════════════════════════════════════════
async def _ab_none(ctx: Context, **_):
    ctx.meta["engine"] = "http"
    ctx.note("antibot: direct HTTP")


async def _ab_smart(ctx: Context, max_tier: int = 4, **_):
    # smart_fetch auto-escalates the 5-tier ladder + replays banked session trust.
    ctx.meta["engine"] = "smart"
    ctx.meta["max_tier"] = max_tier
    ctx.note("antibot: auto-escalating stealth ladder")


async def _solve_hcaptcha_if_present(ctx: Context, page) -> bool:
    """Best-effort: if an hCaptcha widget is up, try the free checkbox click, then
    (if configured) the 2captcha hCaptcha solver. Camoufox often clears Incapsula's
    JS interrogation without any captcha, so this only fires when one actually shows."""
    try:
        frames = [f for f in page.frames if "hcaptcha" in (f.url or "").lower()]
        if not frames:
            return False
        ctx.note("antibot: hCaptcha present — trying checkbox click")
        for fr in frames:
            try:
                cb = await fr.query_selector("#checkbox, .check")
                if cb:
                    await cb.click()
                    await page.wait_for_timeout(4000)
            except Exception:
                pass
        # paid fallback (2captcha) if the key is configured and it's still up
        try:
            from abom81 import twocaptcha
            if twocaptcha.configured() and any("hcaptcha" in (f.url or "").lower() for f in page.frames):
                import re
                src = await page.content()
                m = re.search(r'data-sitekey=["\']([a-f0-9-]+)', src)
                if m:
                    ctx.note("antibot: solving hCaptcha via 2captcha")
                    from abom81 import solvers
                    res = solvers.solve_hcaptcha(page.url, m.group(1)) if hasattr(solvers, "solve_hcaptcha") else {}
                    tok = res.get("token")
                    if tok:
                        await page.evaluate(
                            "(t)=>{document.querySelectorAll('[name=h-captcha-response],[name=g-recaptcha-response]')"
                            ".forEach(e=>e.value=t);}", tok)
        except Exception:
            pass
        return True
    except Exception:
        return False


async def _ab_camoufox_session(ctx: Context, warm: bool = False, solve_captcha: bool = True,
                               clear_timeout_ms: int = 20000, ready_selector: str = "",
                               clear_tries: int = 4, **_):
    """Open ONE Camoufox (Firefox, coherent fingerprint) session, clear the WAF/JS
    challenge (Incapsula interrogation, Cloudflare), solve an hCaptcha if one appears,
    and keep the page open for every fetch.form_search that follows — the "solve once,
    reuse the session for all searches" pattern. Banks the clearance cookie for HTTP
    replay too. `ready_selector` (e.g. the search button) is retried until present, so
    a flaky WAF that doesn't clear on the first load gets reloaded up to `clear_tries`
    times. Registers teardown so the browser closes when the recipe ends."""
    from camoufox.async_api import AsyncCamoufox
    from abom81.stealth import _await_challenge_clear
    import time
    cm = AsyncCamoufox(headless=True, humanize=1.5, block_images=True)
    browser = await cm.__aenter__()
    ctx.on_cleanup(lambda: cm.__aexit__(None, None, None))
    page = await (await browser.new_context(no_viewport=True)).new_page()
    t0 = time.time()
    cleared = False
    for attempt in range(max(1, clear_tries)):
        try:
            await page.goto(ctx.target["url"], wait_until="domcontentloaded", timeout=60000)
        except Exception:
            pass
        cleared = await _await_challenge_clear(page, timeout_ms=clear_timeout_ms)
        if not ready_selector:
            break
        try:                                      # verify the real page is up
            await page.wait_for_selector(ready_selector, timeout=8000)
            cleared = True
            break
        except Exception:
            ctx.note(f"antibot: WAF not cleared (attempt {attempt + 1}), reloading")
            await page.wait_for_timeout(3000)
    if solve_captcha:
        await _solve_hcaptcha_if_present(ctx, page)
    from abom81 import cost
    cost.current().add_browser_sec(time.time() - t0)
    ctx.meta["page"] = page
    ctx.meta["engine"] = "camoufox_session"
    try:                                          # bank clearance for HTTP replay
        from abom81 import cookiejar
        cookies = {c["name"]: c["value"] for c in await page.context.cookies()}
        ua = await page.evaluate("() => navigator.userAgent")
        cookiejar.store(ctx.target["url"], cookies, ua, clearance_only=False)
    except Exception:
        pass
    ctx.note(f"antibot.camoufox_session: session open, challenge cleared={cleared}")


register("antibot.none", "antibot", _ab_none, doc="No protection — direct HTTP.",
         handles=("none",))
register("antibot.smart", "antibot", _ab_smart,
         doc="Auto-escalate httpx→curl_cffi→rnet→scrapling→Camoufox; replay session trust.",
         handles=("cloudflare", "unknown", "rate_limited"))
register("antibot.camoufox_session", "antibot", _ab_camoufox_session,
         doc="One held-open Camoufox session: clear the WAF once + solve hCaptcha, reuse for all searches.",
         available=lambda: _have("camoufox"),
         handles=("incapsula", "incapsula_interrogation", "datadome", "hcaptcha", "js_challenge"))


# ═══════════════════════════════════════════════════════════════════════════
# COVERAGE — "how do I get 100%?"  (compound = owns the whole loop → rows)
# ═══════════════════════════════════════════════════════════════════════════
async def _cov_api_paginate(ctx: Context, page_size: int = 1000, max_pages: int = 1000,
                            max_records: int = 0, **_):
    """Walk every page of a JSON/HTML paginated source (offset/page/cursor/Link/next)."""
    from abom81 import pagination
    res = pagination.paginate(ctx.target["url"], page_size=page_size,
                              max_pages=max_pages, max_records=max_records)
    if res.get("ok"):
        ctx.add_rows(res.get("records", []))
        ctx.meta["mechanism"] = res.get("mechanism")
        ctx.note(f"coverage.api_paginate: {res.get('n')} rows ({res.get('mechanism')})")
    else:
        ctx.note(f"coverage.api_paginate error: {res.get('error')}")


async def _cov_socrata(ctx: Context, page_size: int = 50000, concurrency: int = 8,
                       max_records: int = 0, **_):
    from abom81 import fastapi_harvest
    res = await fastapi_harvest.harvest_socrata(ctx.target["url"].split("?")[0],
                                                page_size=page_size, concurrency=concurrency,
                                                max_records=max_records)
    if res.get("ok"):
        ctx.add_rows(res.get("records", []))
        ctx.note(f"coverage.socrata: {res.get('n')} rows")


async def _cov_crawl(ctx: Context, max_pages: int = 100, max_depth: int = 3,
                     concurrency: int = 6, url_pattern: str = "", **_):
    from abom81 import crawl
    res = await crawl.crawl(ctx.target["url"], max_pages=max_pages, max_depth=max_depth,
                            concurrency=concurrency, url_pattern=url_pattern)
    if res.get("ok"):
        ctx.add_rows(res.get("records", []))
        ctx.note(f"coverage.crawl: {res.get('n', len(res.get('records', [])))} rows")


register("coverage.api_paginate", "coverage", _cov_api_paginate, produces_rows=True,
         doc="Auto-detect + walk every page of a paginated API/HTML source.",
         handles=("json_api", "rest", "offset", "cursor", "link_header"))
register("coverage.socrata", "coverage", _cov_socrata, produces_rows=True,
         doc="Parallel Socrata/REST harvest up to server max page size.",
         handles=("socrata",))
register("coverage.crawl", "coverage", _cov_crawl, produces_rows=True,
         doc="BFS-crawl a whole site with per-page extraction.",
         handles=("multi_page_site",))


# non-compound coverage: yield work-items the fetch+extract bricks consume
async def _cov_single(ctx: Context, term: str = "", **_):
    """One search term (or the target URL itself)."""
    return [{"term": term}] if term else [{"url": ctx.target.get("url", "")}]


register("coverage.single", "coverage", _cov_single,
         doc="A single search term / the target URL — one work-item.",
         handles=("single_term",))


async def _cov_prefix_exhaustive(ctx: Context, depth: int = 2,
                                 alphabet: str = "abcdefghijklmnopqrstuvwxyz",
                                 digits: bool = False, limit: int = 0, **_):
    """Exhaustive name-prefix enumeration — the fix for search-by-name with a result
    cap. depth=2 → 676 terms (fast, may clip a dense prefix at the cap); depth=3 →
    17,576 terms which keep each bucket under a ~500 cap = guaranteed 100% coverage.
    Yields {'term': 'aa'}, {'term': 'ab'}, … for the fetch+extract bricks to run."""
    import itertools
    chars = alphabet + ("0123456789" if digits else "")
    terms = ["".join(c) for c in itertools.product(chars, repeat=depth)]
    if limit:
        terms = terms[:int(limit)]
    ctx.note(f"coverage.prefix_exhaustive: {len(terms)} prefixes (depth {depth})")
    return [{"term": t} for t in terms]


async def _cov_sequential_id(ctx: Context, template: str = "", sample_ids: list = None,
                             start: int = 1, end: int = 1000, **_):
    """Walk a sequential entity-ID space directly (complete, no dedup). `template`
    has a {id} placeholder, or pass `sample_ids` to infer the zero-padded format."""
    fmt = template
    if not fmt and sample_ids:
        from abom81 import aspnet
        f = aspnet.detect_id_format(sample_ids)
        fmt = (f or {}).get("template", "")
    items = []
    for i in range(int(start), int(end) + 1):
        items.append({"id": fmt.format(i) if fmt else str(i)})
    ctx.note(f"coverage.sequential_id: {len(items)} ids")
    return items


register("coverage.prefix_exhaustive", "coverage", _cov_prefix_exhaustive,
         doc="Exhaustive 2/3-letter name-prefix enumeration to beat a result cap.",
         handles=("search_by_name", "result_cap"))
register("coverage.sequential_id", "coverage", _cov_sequential_id,
         doc="Walk a sequential entity-ID space (complete, no dedup).",
         handles=("sequential_id", "aspnet"))


# ═══════════════════════════════════════════════════════════════════════════
# FETCH — "pull one item → response"  (for non-compound coverage)
# ═══════════════════════════════════════════════════════════════════════════
async def _fetch_http(ctx: Context, item: dict = None, **_):
    from abom81 import fetch as _f
    url = (item or {}).get("url") or ctx.target.get("url", "")
    r = await _f.afetch(url, max_tier=ctx.meta.get("max_tier", 4))
    return {"url": url, "status": r.status, "html": r.html, "ok": r.ok(),
            "engine": r.engine}


async def _fetch_form_search(ctx: Context, item: dict = None, action: str = "",
                             field: str = "", params: dict = None, method: str = "post",
                             field_selector: str = "", submit_selector: str = "",
                             result_selector: str = "", pre_actions: list = None,
                             reload_before: bool = True, **_):
    """Run one search per work-item. If a browser antibot brick opened a session
    (ctx.meta['page']), DRIVE that page — reset to the search form, run `pre_actions`
    (e.g. click a 'Starts With' radio), fill `field_selector` with the term, click
    `submit_selector`, wait for `result_selector`, return the result HTML. Otherwise
    POST the form over HTTP (`action`/`field`/`params`), replaying any banked cookie."""
    term = (item or {}).get("term", "")

    page = ctx.meta.get("page")
    if page is not None:                          # browser-session mode (WAF-gated forms)
        import time
        from abom81 import cost
        t0 = time.time()
        try:
            if reload_before:
                await page.goto(ctx.target["url"], wait_until="domcontentloaded", timeout=45000)
                await page.wait_for_timeout(400)
            for sel in (pre_actions or []):
                try:
                    await page.click(sel, timeout=5000)
                except Exception:
                    pass
            if field_selector:
                await page.fill(field_selector, term, timeout=12000)
            if submit_selector:
                try:
                    await page.click(submit_selector, timeout=8000)
                except Exception:                 # button covered/slow → submit via Enter
                    if field_selector:
                        await page.focus(field_selector)
                        await page.keyboard.press("Enter")
                    else:
                        raise
            if result_selector:
                try:
                    await page.wait_for_selector(result_selector, timeout=15000)
                except Exception:
                    pass
            await page.wait_for_timeout(1200)
            html = await page.content()
            try:                                  # bank the anti-forgery token for detail POSTs
                tok = await page.evaluate(
                    "() => {const e=document.querySelector('input[name=__RequestVerificationToken]');"
                    "return e?e.value:'';}")
                if tok:
                    ctx.meta["token"] = tok
            except Exception:
                pass
            return {"url": page.url, "status": 200, "html": html, "ok": True, "term": term}
        finally:
            cost.current().add_browser_sec(time.time() - t0)

    import httpx
    from urllib.parse import urljoin
    url = urljoin(ctx.target.get("url", ""), action) if action else ctx.target.get("url", "")
    data = dict(params or {})
    if field:
        data[field] = term
    headers = {"User-Agent": "Mozilla/5.0", "X-Requested-With": "XMLHttpRequest",
               "Referer": ctx.target.get("url", "")}
    # replay any clearance cookie a browser antibot brick banked
    try:
        from abom81 import cookiejar
        rec = cookiejar.get(url)
        if rec and rec.get("cookies"):
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in rec["cookies"].items())
            if rec.get("ua"):
                headers["User-Agent"] = rec["ua"]
    except Exception:
        pass
    from abom81 import cost
    try:
        with httpx.Client(follow_redirects=True, timeout=60, headers=headers) as c:
            r = c.post(url, data=data) if method == "post" else c.get(url, params=data)
        cost.current().add_http(1)
        return {"url": url, "status": r.status_code, "html": r.text,
                "ok": r.status_code < 400}
    except Exception as e:
        return {"url": url, "status": None, "html": "", "ok": False, "error": str(e)[:80]}


register("fetch.http", "fetch", _fetch_http,
         doc="Fetch one URL through the stealth ladder → response {html,status}.")
register("fetch.form_search", "fetch", _fetch_form_search,
         doc="POST a search form per work-item (term→field); replays banked clearance cookies.")


async def _ex_screenshot(ctx: Context, response: dict = None, path: str = "", **_):
    from abom81 import vision
    r = vision.screenshot_to_table(path or (response or {}).get("path", ""))
    return r.get("rows", []) if r.get("ok") else []


async def _ex_document(ctx: Context, response: dict = None, path: str = "", **_):
    from abom81 import documents
    r = documents.extract_document(path or (response or {}).get("path", ""))
    tables = r.get("tables", []) if isinstance(r, dict) else []
    rows = []
    for t in tables:
        rows.extend(t.get("rows", []) if isinstance(t, dict) else [])
    return rows


register("extract.screenshot", "extract", _ex_screenshot,
         doc="OCR a page screenshot into a table (needs vision extra).",
         available=lambda: _have("rapidocr_onnxruntime"))
register("extract.document", "extract", _ex_document,
         doc="Tables/fields out of a PDF/image (needs documents extra).",
         available=lambda: _have("fitz"))


# ═══════════════════════════════════════════════════════════════════════════
# EXTRACT — "response → rows"
# ═══════════════════════════════════════════════════════════════════════════
async def _ex_json(ctx: Context, response: dict = None, **_):
    from abom81.util import load_json, extract_records
    body = (response or {}).get("html", "")
    return extract_records(load_json(body)) or []


async def _ex_selectorless(ctx: Context, response: dict = None, examples: list = None, **_):
    from abom81 import selectorless
    html = (response or {}).get("html", "")
    r = selectorless.mine_records(html, examples=examples)
    return r.get("records", []) if r.get("count") else []


async def _ex_embedded(ctx: Context, response: dict = None, **_):
    from abom81 import embedded
    html = (response or {}).get("html", "")
    r = embedded.extract(html)
    rows = []
    for rs in r.get("record_sets", []):
        rows.extend(rs.get("records", []) if isinstance(rs, dict) else [])
    return rows


async def _ex_grid(ctx: Context, response: dict = None, id_from: str = "",
                   id_col: str = "_id", **_):
    """Parse an HTML <table> into rows (header → keys). `id_from` is an optional regex
    (one capture group) applied to each row's RAW html to pull a hidden id — e.g. the
    businessId inside an onclick like GetBusinessSearchResultById('1192730') — into
    `id_col`, so a later detail-enrich brick can open each row's detail page."""
    import re
    from html import unescape
    html = (response or {}).get("html", "")
    m = re.search(r"<table\b[^>]*>(.*?)</table>", html, re.S | re.I)
    if not m:
        return []
    body = m.group(1)
    trs = re.findall(r"<tr\b[^>]*>(.*?)</tr>", body, re.S | re.I)
    if not trs:
        return []
    def cells(tr, tag):
        return [unescape(re.sub(r"<[^>]+>", " ", c)).strip()
                for c in re.findall(rf"<{tag}\b[^>]*>(.*?)</{tag}>", tr, re.S | re.I)]
    header = cells(trs[0], "th") or cells(trs[0], "td")
    id_rx = re.compile(id_from) if id_from else None
    rows = []
    for tr in trs[1:]:
        tds = cells(tr, "td")
        if not tds:
            continue
        row = {(header[i] if i < len(header) else f"col{i}"): v
               for i, v in enumerate(tds)}
        if id_rx:
            im = id_rx.search(unescape(tr))
            if im:
                row[id_col] = im.group(1)
        rows.append(row)
    return rows


register("extract.json", "extract", _ex_json,
         doc="Pull the record array out of a JSON response.")
register("extract.selectorless", "extract", _ex_selectorless,
         doc="Mine the dominant repeating structure — no CSS selectors.")
register("extract.embedded", "extract", _ex_embedded,
         doc="Records hydrated in page JSON (__NEXT_DATA__, Apollo, …).")
register("extract.grid", "extract", _ex_grid,
         doc="Parse an HTML <table> into rows (header → keys).")


# ═══════════════════════════════════════════════════════════════════════════
# FINISH — "rows → clean output"  (run in order)
# ═══════════════════════════════════════════════════════════════════════════
_GEO_FIELDS = ("City", "city", "business_city", "mailing_city", "PhysicalCity",
               "Business Address", "address", "Address", "principal_address",
               "Zip", "zip", "Zip Code", "ZipCode", "County", "county")


async def _fin_geo_filter(ctx: Context, cities: list = None, zips: list = None,
                          county: str = "", fields: list = None, **_):
    """Keep only rows whose address/city/zip/county matches the target area.
    Southern Nevada = Clark County: pass the Clark city list and/or 889xx/890-891xx zips."""
    cities = {c.lower().strip() for c in (cities or [])}
    zips = {str(z).strip() for z in (zips or [])}
    county = county.lower().strip()
    fields = fields or list(_GEO_FIELDS)
    if not (cities or zips or county):
        return
    kept = []
    for r in ctx.rows:
        blob = " ".join(str(r.get(f, "")) for f in fields).lower()
        hit = ((cities and any(c in blob for c in cities))
               or (zips and any(z in blob for z in zips))
               or (county and county in blob))
        if hit:
            kept.append(r)
    ctx.note(f"finish.geo_filter: {len(ctx.rows)} → {len(kept)} rows")
    ctx.rows = kept


async def _fin_dedupe(ctx: Context, keys: list = None, **_):
    seen, out = set(), []
    keys = keys or []
    for r in ctx.rows:
        k = tuple(str(r.get(x, "")) for x in keys) if keys else tuple(sorted(r.items()))
        if k in seen:
            continue
        seen.add(k)
        out.append(r)
    ctx.note(f"finish.dedupe: {len(ctx.rows)} → {len(out)} rows")
    ctx.rows = out


async def _fin_refine(ctx: Context, dedupe_keys: list = None, fuzzy: bool = False,
                      threshold: int = 88, **_):
    from abom81 import refine
    r = refine.refine(ctx.rows, dedupe_keys=dedupe_keys, fuzzy=fuzzy, threshold=threshold)
    if r.get("ok"):
        ctx.rows = r.get("records", ctx.rows)
        ctx.meta["quality"] = r.get("quality")
        ctx.note(f"finish.refine: {r.get('n_out')} rows, {r.get('duplicates_removed')} dups removed")


async def _fin_export(ctx: Context, out: str = "", fmt: str = "auto", **_):
    from abom81 import export
    if not out:
        ctx.note("finish.export: no `out` path — skipped")
        return
    res = export.export_records(ctx.rows, out, fmt)
    ctx.meta["export"] = res
    ctx.note(f"finish.export: {res.get('note', res)}")


async def _fin_enrich_detail(ctx: Context, detail_url: str = "", url_template: str = "",
                             js_nav: str = "", id_field: str = "_id", id_param: str = "id",
                             method: str = "post", use_token: bool = True, fields: dict = None,
                             selectors: dict = None, max_rows: int = 0, nav_timeout: int = 15000,
                             detag: bool = True, **_):
    """Fetch each row's DETAIL page and merge fields (address, city, owner/officers…)
    the list grid didn't carry — the second stage that makes geo-filtering possible.
    Three ways to reach a detail, in priority order:
      • `js_nav` — a JS expression with `{id}`, evaluated in the held browser session to
        drive the SITE's OWN navigation (e.g. NV's `$.submitForm('/EntitySearch/
        BusinessInformation', {{businessId:"{id}"}})`). The right mode when a bare POST
        is rejected (500) because the server demands the real navigation flow. Chains
        detail→detail since the nav helper stays global on every page.
      • `detail_url` + `id_param` — POST/GET the id (+ optional anti-forgery token).
      • `url_template` with `{id}` — a plain GET URL per row.
    `id_field` is the row column with the id (default `_id` from extract.grid's id_from).
    `fields` maps {out_key: regex-with-one-group} applied to the detail HTML. Browser
    modes carry the WAF clearance; else plain HTTP. EXPENSIVE (one nav/row)."""
    fields = fields or {}
    page = ctx.meta.get("page")
    token = ctx.meta.get("token", "") if use_token else ""
    rows = ctx.rows[: int(max_rows)] if max_rows else ctx.rows
    import re
    import time
    from abom81 import cost
    n, t0 = 0, time.time()
    for r in rows:
        rid = str(r.get(id_field, "")).strip()
        if not rid:
            continue
        html = ""
        try:
            if js_nav and page is not None:       # drive the site's own navigation JS
                expr = js_nav.replace("{id}", rid)
                try:
                    async with page.expect_navigation(timeout=nav_timeout):
                        await page.evaluate(expr)
                except Exception:
                    await page.wait_for_timeout(800)
                await page.wait_for_timeout(600)
                html = await page.content()
            elif detail_url:                      # POST/GET the id (+ token) to one endpoint
                form = {id_param: rid}
                if token:
                    form["__RequestVerificationToken"] = token
                if page is not None:
                    resp = await (page.request.post(detail_url, form=form) if method == "post"
                                  else page.request.get(detail_url, params=form))
                    html = await resp.text()
                else:
                    import httpx
                    html = (httpx.post(detail_url, data=form, timeout=30) if method == "post"
                            else httpx.get(detail_url, params=form, timeout=30)).text
                    cost.current().add_http(1)
            elif url_template:
                url = url_template.replace("{id}", rid)
                if page is not None:
                    resp = await page.request.get(url)
                    html = await resp.text()
                else:
                    import httpx
                    html = httpx.get(url, timeout=30, follow_redirects=True,
                                     headers={"User-Agent": "Mozilla/5.0"}).text
                    cost.current().add_http(1)
            haystack = html
            if detag:                             # label/value split by tags → detag first
                from html import unescape
                haystack = re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html)))
            for key, rx in fields.items():
                m = re.search(rx, haystack, re.S | re.I)
                if m:
                    r[key] = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", m.group(1))).strip()[:200]
            n += 1
        except Exception:
            continue
    if page is not None:
        cost.current().add_browser_sec(time.time() - t0)
    ctx.note(f"finish.enrich_detail: enriched {n}/{len(rows)} rows from detail pages")


register("finish.geo_filter", "finish", _fin_geo_filter,
         doc="Keep rows in a target area by city/zip/county (e.g. Clark County).",
         handles=("geo_scope",))
register("finish.enrich_detail", "finish", _fin_enrich_detail,
         doc="Per-row detail-page fetch to add address/city/owners (enables geo-filter).",
         handles=("detail_enrichment", "geo_scope"))
register("finish.dedupe", "finish", _fin_dedupe, doc="Drop duplicate rows by key(s).")
register("finish.refine", "finish", _fin_refine,
         doc="Type-infer + schema-union + dedupe + quality score.")
register("finish.export", "finish", _fin_export,
         doc="Write rows to csv/tsv/json/jsonl/parquet/xlsx.",
         available=lambda: True)
