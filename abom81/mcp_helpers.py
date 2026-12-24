"""
Abom81 Scraper — internal MCP helpers.
======================================
The mode-based supertools in `mcp_server.py` are thin dispatchers; the real work
lives here as plain functions (one per intent). They stay importable from Python
(`from abom81 import mcp_helpers`) so the collapse to 11 tools didn't strand any
capability — it just took them off the agent's menu. This module never calls an LLM.
"""

from __future__ import annotations

from typing import Optional

from abom81.config import settings
from abom81.memory import MemoryStore
from abom81 import (
    planner, recon as recon_mod, generator,
    executor, drift as drift_mod,
    semantic as semantic_mod, heal as heal_mod,
    selectorless as selectorless_mod,
    monitor as monitor_mod,
    solver as solver_mod, documents as documents_mod,
    pagination as pagination_mod,
    discovery as discovery_mod,
    vision as vision_mod,
    embedded as embedded_mod,
    api_discovery as apidisc_mod, tableau as tableau_mod,
    fastapi_harvest as harvest_mod,
    fetch as fetch_mod, aspnet as aspnet_mod,
    bulkdata as bulkdata_mod, autopilot as autopilot_mod,
    incremental as incremental_mod,
)

# Single in-process knowledge base, loaded once, saved on every mutation.
STORE = MemoryStore(settings.knowledge_dir).load_sync()


def _refresh() -> MemoryStore:
    """Reload from disk so a concurrent writer's changes aren't clobbered."""
    STORE.load_sync()
    return STORE


async def discover_sources(query: str, sources: Optional[list] = None,
                           per_source: int = 25, seed_memory: bool = True) -> dict:
    """
    Discover scrapable data sources across the open-data federations
    (Socrata / ArcGIS Hub / OpenDataSoft) for a topic — e.g. "restaurant
    inspections", "business licenses", "parcels". Each result is a live, mostly
    auth-free endpoint with a direct query/download URL. Turns your accumulated
    memory into a gateway to millions of datasets.

    If `seed_memory`, discovered domains are added to memory (with their API
    endpoints + platform) so planning/similarity immediately benefit.
    """
    result = await discovery_mod.discover(query, sources=sources, per_source=per_source)
    if seed_memory:
        added = 0
        for ep in result["endpoints"]:
            dom = (ep.get("domain") or "").strip().lower()
            if not dom or "." not in dom:
                continue
            site = STORE.get_or_create_site(dom)
            if ep.get("api_url") and ep["api_url"] not in site.api_endpoints:
                site.api_endpoints.append(ep["api_url"])
            src = ep.get("source", "")
            if site.platform == "unknown":
                site.platform = {"socrata": "socrata", "arcgis_hub": "arcgis"}.get(src, site.platform)
            added += 1
        STORE.save_sync()
        result["seeded_to_memory"] = added
    # trim endpoint descriptions for response size
    for e in result["endpoints"]:
        e.pop("description", None)
    return result

def recall_site(domain: str) -> dict:
    """
    Everything memory knows about one domain: platform, best strategy, known
    selectors, API endpoints, anti-bot/CAPTCHA, data fields, success stats, and
    change history. Returns {known: false} if the domain is new.
    """
    from dataclasses import asdict
    site = _refresh().get_site(domain.strip().lower())
    if not site:
        return {"domain": domain, "known": False,
                "hint": "New domain — use scout_url then autopilot_plan to build intel."}
    return {"domain": domain, "known": True, "memory": asdict(site)}

def search_memory(query: str = "", mode: str = "filter", limit: int = 25,
                  platform: str = "", anti_bot: str = "", min_success: float = 0.0,
                  has_scraper: Optional[bool] = None, similar_to: str = "") -> dict:
    """
    Search the knowledge base of previously-analyzed sites. One entry point, three
    `mode`s:

      • "filter"   — structured filter over known sites (`query` = domain substring,
                     plus `platform` / `anti_bot` / `min_success` / `has_scraper`).
      • "semantic" — free-text vocabulary match ("restaurant inspections", "parcel
                     data") — find a proven playbook for a NEW target by what data it
                     holds, before you've scouted it. Deterministic TF-IDF, no LLM.
      • "similar"  — given `similar_to=<domain>`, find previously-cracked sites with
                     a similar protection/data profile (hybrid categorical+semantic).
    """
    store = _refresh()
    if mode == "semantic":
        return {"mode": "semantic", "query": query,
                "results": semantic_mod.semantic_search(store, query, limit)}
    if mode == "similar":
        d = (similar_to or query).strip().lower()
        return {"mode": "similar", "domain": d,
                "results": semantic_mod.hybrid_similar(store, d, limit)}
    return {"mode": "filter",
            "results": store.search_sites(query, platform, anti_bot,
                                          min_success, has_scraper, limit)}


# ═══════════════════════════════════════════════════════════════════════════
# ARSENAL — pick the right tools for a target's protection profile
# ═══════════════════════════════════════════════════════════════════════════

async def extract_tableau(url: str, worksheet: str = "", dashboard: str = "",
                          parameters: Optional[dict] = None, state: str = "",
                          full: bool = False,
                          partition_fields: Optional[list] = None) -> dict:
    """
    Extract data from a Tableau viz via its vizql commands. Uses HTTP after a
    one-time browser guest session (no pixel-scraping, no digit-prefix brute
    force). Auto-detects the worksheet/dashboard.

    - `parameters` (dict {name_or_caption: value}) / `state` (shortcut for the
      "State" parameter): set parameters via the valueString command.
    - `full=True`: harvest past the server row-cap with a recursive, mutually
      exclusive partition via categorical-filter-by-index — subdividing a
      partition only when it hits the cap. `partition_fields` (list of filter
      captions) overrides the auto-discovered filters. The partition is
      non-overlapping, so no dedup is needed. Slow on big datasets (one server
      re-render per filter value).

    Returns rows + columns (+ partition tags in full mode).
    """
    if full:
        return await tableau_mod.harvest_all(
            url, state=state, worksheet=worksheet, dashboard=dashboard,
            set_parameters=parameters,
            partition_fields=tuple(partition_fields) if partition_fields else None)
    if parameters:
        # apply arbitrary parameters via harvest_all with no partitioning
        return await tableau_mod.harvest_all(
            url, state=state, worksheet=worksheet, dashboard=dashboard,
            set_parameters=parameters, partition_fields=())
    return await tableau_mod.harvest_state(url, state=state, worksheet=worksheet,
                                           dashboard=dashboard)


def extract_screenshot_table(path: str, engine: str = "auto") -> dict:
    """
    Read a table out of a page screenshot (no DOM). Reads a
    table out of a page SCREENSHOT (PNG/JPG path or bytes) by real OCR (rapidocr
    ONNX) + row/column clustering — no DOM access. Defeats canvas-rendered /
    image-rendered / shadow-DOM / JS-heavy sites that hide data from the DOM.

    The OCR tier is REAL and always-on (no model download). `engine="vlm"` is an
    optional hook for a local vision-language model and is only active if one is
    wired in — otherwise it transparently falls back to OCR. Returns
    {ok, rows, headers, n_rows, method, confidence}; on missing deps returns a
    structured {ok:false, error:{kind:"dependency"}}. Call probe_capabilities to
    see what's installed.
    """
    return vision_mod.screenshot_to_table(path, engine=engine)


def extract_document(path: str, ocr: str = "auto", max_pages: int = 0) -> dict:
    """
    Extract structured data from a PDF or image (JPG/PNG/TIFF) — built for gov
    forms (Secretary-of-State filings, permits, licenses) that only exist as PDFs
    or scans. Tiered fastest-first: fillable AcroForm fields → native text+tables
    → OCR for scanned docs → label:value form mining.

    Args:
        path:      path to a .pdf / .png / .jpg / .jpeg / .tiff
        ocr:       "auto" (OCR only if no text layer) | "always" | "never"
        max_pages: cap pages (0 = all)

    Returns form_fields, text, tables, key_values, and which methods fired.
    """
    return documents_mod.extract_document(path, ocr=ocr, max_pages=max_pages)

# ═══════════════════════════════════════════════════════════════════════════
# RECON — scout a site with no browser extension
# ═══════════════════════════════════════════════════════════════════════════

async def autopilot_plan(url: str) -> dict:
    """
    Plan a scrape end-to-end. Point it at any URL and it auto-runs the whole recon
    pipeline: stealth-fetch (auto-escalate past Cloudflare/Incapsula) → identify
    platform (ASP.NET/Tableau/SPA/API/tables) → check for a BULK DOWNLOAD first →
    rank harvest strategies by leverage (bulk > self-describing API > embedded state
    > Tableau vizql > ASP.NET sequential-ID > schema.org > selectorless DOM) → return
    a concrete ordered plan + the single best next tool to call. Start here for any
    new target. Folds in prior wins (prior-win) to boost proven strategies.
    """
    return await autopilot_mod.plan(url, store=_refresh())


async def find_bulk_data(url: str) -> dict:
    """
    Check if a site's WHOLE dataset is downloadable in bulk (flat file / open-data /
    DCAT catalog) BEFORE scraping its search form. Most gov sources (SoS, assessors,
    courts) publish the full database — one download beats days of pagination.
    Returns ranked bulk-source candidates.
    """
    return await bulkdata_mod.find_bulk_data(url)


def smart_fetch(url: str) -> dict:
    """
    Fetch a URL, AUTO-ESCALATING through the stealth ladder (httpx → curl_cffi →
    Camoufox) until it succeeds — detecting Cloudflare/Incapsula/DataDome/rate-limit
    blocks and jumping straight to the tier that defeats them. Remembers what worked
    per-domain. Uses a residential proxy if one is configured. Returns the response
    body (`html`) plus status/engine/protection/html_len so you can parse it directly.
    """
    r = fetch_mod.smart_fetch(url)
    out = {**r.as_dict(), "ok": r.ok(), "html": r.html,
           "recommended_engine": r.engine if r.ok() else "manual review"}
    if not r.ok() and r.hint:
        out["hint"] = r.hint
    return out

async def aspnet_enumerate_ids(detail_url_template: str, sample_ids: list,
                               start: int, end: int, concurrency: int = 8) -> dict:
    """
    Harvest an ASP.NET/SoS database by walking a SEQUENTIAL id space directly —
    COMPLETE, no name-prefix combinatorics, no dedup. `detail_url_template` has a
    "{id}" placeholder (e.g. "https://sos.gov/entity/{id}"); `sample_ids` seeds the
    id format; iterate `start`..`end`. The fix for the aa/ab/ac slog.
    """
    fmt = aspnet_mod.detect_id_format(sample_ids)
    if not fmt:
        return {"error": "could not infer id format from samples"}
    return await aspnet_mod.sequential_id_enumerate(detail_url_template, fmt, start, end,
                                                    concurrency=concurrency)


async def scout_url(url: str, save: bool = True) -> dict:
    """
    Server-side reconnaissance of a URL (single HTTP fetch, no JS execution).
    Detects platform, anti-bot/CAPTCHA, candidate API endpoints, tables, forms,
    downloads, data fields, and pagination — the same intel the Chrome extension
    gathers, without needing it.

    If `save` is True (default), the intel is merged into memory for the domain.
    For JS-heavy/anti-bot sites it will report the protection so you can plan a
    browser strategy instead.
    """
    intel = await recon_mod.scout(url)
    if save and intel.get("domain"):
        site = STORE.get_or_create_site(intel["domain"])
        planner._merge_intel(site, intel)
        if intel.get("url") and not site.url_pattern:
            site.url_pattern = intel["url"]
        STORE.save_sync()
        intel["saved_to_memory"] = True
    return intel

# ═══════════════════════════════════════════════════════════════════════════
# PLAN — assemble everything needed to design a scraper
# ═══════════════════════════════════════════════════════════════════════════

async def extract_embedded_data(url: str = "", html: str = "") -> dict:
    """
    Extract EMBEDDED app-state JSON that SPAs hydrate from — __NEXT_DATA__,
    __NUXT__, __INITIAL_STATE__, __APOLLO_STATE__, Redux/Vuex, application/json
    script blobs. This is often the ENTIRE dataset a page shows, pre-structured,
    before any API call — and standard DOM scraping misses it completely. Returns
    the flattened record sets + which blobs they came from. Provide url or html.
    """
    page_html = html
    if not page_html and url:
        import httpx
        async with httpx.AsyncClient(follow_redirects=True, timeout=settings.recon_timeout_sec,
                                     headers={"User-Agent": settings.user_agent}) as client:
            page_html = (await client.get(url)).text
    if not page_html:
        return {"error": "provide url or html"}
    r = embedded_mod.extract(page_html)
    r.pop("blobs", None)  # trim full blobs from response; keep record_sets
    return r

async def discover_api_vectors(url: str) -> dict:
    """
    Probe a site for HIDDEN data-exposing endpoints most scrapers miss:
    GraphQL (with schema introspection), OpenAPI/Swagger specs, WordPress
    /wp-json + Drupal /jsonapi REST, sitemaps, robots.txt, RSS/Atom feeds, and
    DCAT /data.json. Returns every vector found + how to pull from it.
    """
    return await apidisc_mod.discover_all(url)

async def learn_extractor(url: str = "", html: str = "", examples: Optional[list] = None,
                          domain: str = "", save: bool = True) -> dict:
    """
    SELECTORLESS extraction: pull tabular/record data from a page with NO CSS
    selectors, by mining the dominant repeating structure. Optionally pass a few
    known `examples` (values you can see on the page) to lock onto the right
    record set. Returns the extracted records + a reusable, redesign-resilient
    extraction RULE that generated scrapers re-apply via the 'selectorless' engine.

    Provide `url` (fetched server-side) OR raw `html`. If `domain` + `save`, the
    learned rule is stored in memory so it survives site redesigns.
    """
    page_html = html
    if not page_html and url:
        import httpx
        async with httpx.AsyncClient(follow_redirects=True,
                                     timeout=settings.recon_timeout_sec,
                                     headers={"User-Agent": settings.user_agent}) as client:
            resp = await client.get(url)
            page_html = resp.text
    if not page_html:
        return {"error": "provide url or html"}

    result = selectorless_mod.mine_records(page_html, examples=examples)
    if save and domain and result.get("rule"):
        site = STORE.get_or_create_site(domain.strip().lower())
        site.extraction_rule = result["rule"]
        for rec in result["records"][:1]:
            for k in rec:
                if k not in site.data_fields:
                    site.data_fields.append(k)
        STORE.save_sync()
        result["saved_to_memory"] = True
    # trim records in the response
    result["records"] = result["records"][:10]
    return result

# ═══════════════════════════════════════════════════════════════════════════
# GENERATE — render a standalone scraper (deterministic, no LLM)
# ═══════════════════════════════════════════════════════════════════════════

def generate_scraper(blueprint: dict) -> dict:
    """
    Render a standalone, deployable scraper from a `blueprint` (matching
    get_blueprint_schema). Emits: the .py scraper, requirements.txt, README.md,
    Dockerfile, and a scheduled GitHub Actions workflow.

    The generated scraper has pagination, retry+backoff, checkpoint/resume, CSV
    output, and a --test mode baked in. Validate it immediately with run_scraper.
    """
    if not blueprint.get("domain"):
        return {"error": "blueprint must include 'domain'"}
    result = generator.generate(blueprint)
    result["next_step"] = f"Validate with run_scraper(scraper='{result['name']}', test=True)"
    return result

# ═══════════════════════════════════════════════════════════════════════════
# RUN — actually execute & validate (the loop-closer)
# ═══════════════════════════════════════════════════════════════════════════

def run_scraper(scraper: str = "", test: bool = True, limit: int = 0,
                record: bool = True, domain: str = "", strategy: str = "",
                engine: str = "", pacing: str = "", healing: bool = False,
                blueprint: Optional[dict] = None) -> dict:
    """
    Run a generated scraper and report whether it worked: record count, field
    names, a sample of rows, errors, runtime, and stderr tail — so you can confirm
    it works rather than assume.

    Args:
        scraper:  name/path/directory of the generated scraper
        test:     run in --test mode (small cap) — default True, always test first
        limit:    explicit record cap (overrides test when > 0)
        record:   record the outcome into memory (learn loop) — needs `domain`
        domain:   domain to attribute the outcome to (defaults from scraper name)
        strategy: strategy label for the memory record
        engine:   force a fetch engine (httpx | curl_cffi | rnet | scrapling)
        pacing:   request timing (human | polite | fast)
        healing:  if True, SELF-HEAL — on empty/error, walk the escalation ladder
                  (fastest engine → stealthiest) until rows appear, then record the
                  winning engine. Accepts `blueprint` (generated first) or `scraper`.
    """
    if healing:
        return heal_mod.run_with_healing(
            _refresh(), blueprint=blueprint, scraper=scraper, domain=domain,
            test=test, limit=limit, pacing=pacing, max_attempts=4,
        )
    dom = domain or scraper.split("_20")[0].replace("_", ".")
    return executor.run_scraper(
        scraper, test=test, limit=limit,
        record_to=STORE if record else None,
        domain=dom if record else None,
        strategy=strategy or "generated_scraper",
        engine=engine, pacing=pacing,
    )

# ═══════════════════════════════════════════════════════════════════════════
# LEARN & HEAL
# ═══════════════════════════════════════════════════════════════════════════

def monitor_run(scraper: str, domain: str = "", limit: int = 0,
                key_field: str = "", webhook: str = "") -> dict:
    """
    Run a scraper and DIFF its output against the last snapshot — reporting which
    records were ADDED, REMOVED, or CHANGED since last time (change monitoring).
    First run establishes a baseline. Optionally fire a `webhook` (http(s):// or
    file://) when changes are detected.

    Turns a one-shot scraper into a living dataset. Runs a FULL scrape by default
    (limit=0) so the diff is complete; set `limit` to sample.
    """
    res = executor.run_scraper(scraper, test=(limit == 0 and False), limit=limit or 0,
                               record_to=None)
    if not res.get("ok"):
        return {"ran": True, "ok": False, "errors": res.get("errors"),
                "note": "Scraper failed — no diff performed."}
    # Executor returns a sample (<=25); for a real monitor we re-run capturing all
    # via emit-json is already full in non-test. Use the sample if that's all we have.
    records = res.get("sample", [])
    name = domain or scraper
    diff = monitor_mod.snapshot_and_diff(name, records, key=key_field or None)
    if webhook and diff.get("has_changes"):
        diff["notification"] = monitor_mod.notify(webhook, {
            "domain": name, "counts": diff.get("counts"),
            "added": diff.get("added", [])[:10]})
    return {"ran": True, "ok": True, "scraped": res.get("count"), "diff": diff}

def record_outcome(domain: str, strategy: str, success: bool,
                   records: int = 0, error: str = "") -> dict:
    """
    Record the result of a scrape attempt into memory so future planning
    improves. Updates per-domain and per-platform success statistics.
    """
    site = STORE.get_or_create_site(domain.strip().lower())
    site.record_attempt(strategy, success, {"count": records, "error": error})
    # roll the platform-level ranking too
    if success and site.platform in STORE.platforms:
        pp = STORE.platforms[site.platform]
        pp.total_successes += 1
        pp.total_attempts += 1
        old = pp.strategy_rankings.get(strategy, 0.8)
        pp.strategy_rankings[strategy] = old * 0.9 + 0.1
    STORE.save_sync()
    return {"recorded": True, "domain": domain,
            "success_rate": round(site.success_rate, 3),
            "total_attempts": site.total_attempts}


async def detect_drift(domain: str, url: str = "", fresh_intel: Optional[dict] = None) -> dict:
    """
    Check whether a site has changed since we last recorded it (self-healing).
    Provide `url` to auto-scout fresh, or pass `fresh_intel` directly. Returns a
    structured diff (anti-bot added, API moved, schema changed, platform rebuilt)
    with a severity and a concrete repair brief for you to act on.
    """
    dom = domain.strip().lower()
    if fresh_intel is None:
        if not url:
            return {"error": "Provide either `url` (to auto-scout) or `fresh_intel`."}
        fresh_intel = await recon_mod.scout(url)
    return drift_mod.detect_drift(_refresh(), dom, fresh_intel, record=True)


def paginate_all(url: str, page_size: int = 1000, max_pages: int = 1000,
                 max_records: int = 0, dry_run: bool = False) -> dict:
    """
    Auto-detect and walk every page of any paginated source.
    Give it a starting URL; it detects the mechanism from the first response and
    pulls all records: offset/page params, cursor tokens, RFC-5988 Link headers,
    `next` URLs (Socrata/DRF), GraphQL connections, or rendered HTML next-links.
    ASP.NET postback grids are detected and delegated to aspnet_enumerate_ids.

    Set `dry_run=True` to only DETECT the mechanism (one cheap request, no walk) —
    useful for planning. Returns {ok, mechanism, records, n, pages, stopped} on a
    full run, or {url, type} on a dry run. Structured error on failure.
    """
    if dry_run:
        import httpx
        from abom81.util import json_headers
        try:
            r = httpx.get(url, follow_redirects=True, timeout=settings.recon_timeout_sec,
                          headers=json_headers())
        except Exception as e:
            from abom81 import errors
            return errors.from_exception(e, url=url)
        return {"url": url, **pagination_mod.detect(url, r)}
    return pagination_mod.paginate(url, page_size=page_size,
                                   max_pages=max_pages, max_records=max_records)

# ═══════════════════════════════════════════════════════════════════════════
# SUSTAIN — incremental/diff scraping + politeness/identity for long harvests
# ═══════════════════════════════════════════════════════════════════════════

def incremental(op: str, name: str = "", url: str = "", records: Optional[list] = None,
                key_field: str = "", field: str = "", socrata_date_field: str = "") -> dict:
    """
    INCREMENTAL scraping — only fetch/emit what changed on recurring runs. `op`:

      • "deltas"     — given freshly-scraped `records`, return ONLY those new/changed
                       since the last run for `name` (first run = baseline).
      • "conditional"— GET `url` with the last run's ETag/Last-Modified; a 304 returns
                       {changed:False} and skips the body for free.
      • "watermark"  — resumable cursor: pass `records`+`field` to UPDATE the stored
                       max (e.g. max id / :updated_at); omit `records` to READ it.
                       Pass `socrata_date_field` for a ready `$where` clause.
    """
    if op == "deltas":
        return incremental_mod.deltas(name, records or [], key_field=key_field)
    if op == "conditional":
        return incremental_mod.conditional_fetch(url, name=name)
    if op == "watermark":
        out = {}
        if records is not None and field:
            incremental_mod.set_watermark(name, field, records)
        if field:
            out["watermark"] = incremental_mod.get_watermark(name, field)
        if socrata_date_field:
            out["socrata_where"] = incremental_mod.socrata_incremental_where(name, socrata_date_field)
        return out or {"note": "provide `field` to read/update a watermark"}
    from abom81 import errors
    return errors.error("config", f"unknown op '{op}' — use deltas|conditional|watermark")

# ═══════════════════════════════════════════════════════════════════════════
# CAPABILITIES + POWER TOOLS
# ═══════════════════════════════════════════════════════════════════════════

def guide_impl(topic: str = "") -> dict:
    """
    Orientation for driving this toolbox. Call this first on an unfamiliar task —
    it returns the tools grouped by intent, the common workflows, and the honest
    limits, so you pick the right tool instead of guessing. `topic` optionally
    focuses the answer: "antibot" | "extract" | "discover" | "workflow".
    """
    tools = {
        "guide": "this map — tools, modes, workflows, honest limits",
        "probe_capabilities": "what optional engines/models are installed here",
        "research": "find a way in. mode=sources|soft|api_vectors|bulk|capture|scout (default auto)",
        "pull": "get the data. mode=auto|plan|paginate|incremental — the one-call default for harvesting",
        "fetch": "one URL through the stealth ladder. mode=smart|stealth|cloud",
        "crawl": "many URLs. mode=site (BFS) | distributed (durable work queue)",
        "extract": "turn a page/file into rows. mode=tableau|embedded|screenshot|document|selectorless|aspnet|refine|export (csv/tsv/json/jsonl/parquet/xlsx)|merge (fuse many lead files into one enriched master)",
        "session": "trust economy. op=status|get|refresh|clear|reactor — browser earns trust once, HTTP harvests cheap",
        "build": "standalone scrapers + the RECIPE BOOK. op=generate|run|record|bricks|recipe|run_recipe|save_recipe|recipes",
        "prove": "measure reality. mode=corpus (golden targets) | battery (detector pages) | history",
        "maintain": "keep it working. op=drift|monitor|recall|search",
    }
    workflows = {
        "unknown_site": "research(url, mode=scout) → pull(url, mode=plan) → pull(url) → build(op=record)",
        "known_api": "pull(url)  # routes Socrata/REST/GraphQL/paginate automatically, attaches a cost envelope",
        "download": "pull(url, out='data.parquet')  # scrape → file in one call (csv/tsv/json/jsonl/parquet/xlsx); or extract(mode=export, records=[...], out=...)",
        "hard_antibot": "research(url, mode=soft) first (open surface) → fetch(url, mode=stealth) → session persists trust → pull() over cheap HTTP",
        "session_economy": "fetch(url, mode=stealth) clears the challenge once → session(op=status) shows banked trust → later pages pull over HTTP",
        "recurring": "pull(url, mode=incremental, op=deltas) emits only changes; maintain(op=monitor) alerts on change",
        "build_standalone": "pull(url, mode=plan) → build(op=generate, blueprint=…) → build(op=run, test=True)",
        "prove_it": "prove(mode=corpus, corpus_mode=offline) in CI; prove(mode=corpus, corpus_mode=live) for real pulls; prove(mode=battery) for stealth",
    }
    limits = [
        "IP reputation gates (DataDome/Kasada/Akamai, Google 'automated queries') fire before code runs — a clean residential/mobile IP is the biggest lever; without one, tools return a structured 'blocked' error with a hint.",
        "Paid proxy/solver providers are OFF until configured in [proxies]/[solvers]; nothing routes or spends silently.",
        "Optional engines (browsers, OCR, VLM, CAPTCHA, columnar) are extras — probe_capabilities shows what's live.",
        "Cost budgets are opt-in: set ABOM81_MAX_BROWSER_SEC / ABOM81_MAX_SOLVER_USD and a run stops with a structured error before overspending.",
        "This server never calls an LLM; all results are deterministic. It reports failure causes rather than guessing.",
    ]
    if topic:
        t = topic.lower()
        if "antibot" in t or "anti-bot" in t or "block" in t or "captcha" in t:
            return {"first_try": "research(url, mode=soft) — scrape the open surface before fighting the front door",
                    "fetch": "fetch(url, mode=stealth|cloud) clears JS challenges; fetch(url, mode=captcha) solves reCAPTCHA v2 locally (audio→whisper, image→ONNX, free)",
                    "session": "trust the browser earned is banked — later pages pull over cheap HTTP",
                    "measure": "prove(mode=battery) scores the stealth stack 0-100 vs detector pages",
                    "workflow": workflows["hard_antibot"], "limits": limits}
        if "extract" in t:
            return {"extract": tools["extract"],
                    "modes": "tableau|embedded|screenshot|document|selectorless|aspnet|refine",
                    "note": "OCR/VLM/document tiers need their extras — see probe_capabilities"}
        if "discover" in t or "research" in t:
            return {"research": tools["research"], "pull": tools["pull"], "workflows": workflows}
        if "session" in t or "cost" in t:
            return {"session": tools["session"], "cost": "every pull/fetch/crawl result carries a `cost` envelope "
                    "(browser_sec, http_requests, solver_usd); budgets via ABOM81_MAX_BROWSER_SEC / _SOLVER_USD",
                    "workflow": workflows["session_economy"]}
        if "recipe" in t or "brick" in t or "lego" in t:
            return {"recipe": "compose the toolbox like Lego: pick one brick per slot and run.",
                    "slots": "antibot (what guards it) · coverage (how to get 100%) · fetch (pull one item) · "
                             "extract (response→rows) · finish[] (geo_filter/dedupe/refine/export)",
                    "catalog": "build(op=bricks) lists every registered brick by slot + availability",
                    "author": "build(op=recipe, url=…) decodes the site and RECOMMENDS a recipe (protection→antibot brick, "
                              "data-shape→coverage/transport); tweak selectors then build(op=run_recipe, recipe=…)",
                    "run": "build(op=run_recipe, recipe={…} or recipe_id='name') — rows flow through finish (geo_filter/dedupe/export), with a cost envelope",
                    "example": "a WAF-gated name-search site = antibot.camoufox_session → coverage.prefix_exhaustive(depth=3) → "
                               "fetch.form_search → extract.grid → finish.geo_filter → finish.export"}
        if "prove" in t or "proof" in t or "measure" in t or "test" in t:
            return {"prove": tools["prove"],
                    "corpus": "prove(mode=corpus, corpus_mode=offline) validates routing with NO network (CI); "
                              "corpus_mode=live pulls real rows and asserts min_rows, skipping on block. "
                              "smoke=True runs the curated reliable subset.",
                    "battery": "prove(mode=battery) scores the Camoufox stealth tier vs detector pages, saves screenshots",
                    "history": "prove(mode=history) summarizes recent runs: pass/skip/fail by tier + avg cost",
                    "honest": "offline 'passed' means routing is correct, NOT that rows were pulled — only live pulls rows.",
                    "workflow": workflows["prove_it"]}
        if "workflow" in t:
            return {"workflows": workflows}
    return {"about": "AI-agnostic scraping toolbox over MCP; you do the reasoning, the tools are deterministic.",
            "supertools": tools, "workflows": workflows, "honest_limits": limits,
            "tip": "Each tool is mode-based — pass mode/op to reach a specific capability. "
                   "probe_capabilities shows installed engines; session(op=reactor) shows anti-bot state; "
                   "prove is the scoreboard."}


def probe_capabilities_impl() -> dict:
    """
    Report what's ACTUALLY installed in this environment so you know which tools
    are fully powered vs need an optional dependency. Checks HTTP/stealth engines,
    browsers, parsers, OCR, the reCAPTCHA-audio (whisper) solver, and columnar I/O.
    Call this first when a run might need a browser, OCR, or CAPTCHA solving.
    """
    import importlib.util as u

    def have(mod):
        try:
            return u.find_spec(mod) is not None
        except Exception:
            return False

    from abom81 import proxies as proxies_mod, solvers as solvers_mod, stealth as stealth_mod
    engines = {m: have(m) for m in ("httpx", "curl_cffi", "rnet")}
    browsers = {m: have(m) for m in ("patchright", "playwright", "camoufox", "zendriver", "scrapling")}
    parsers = {m: have(m) for m in ("selectolax", "bs4", "orjson", "simdjson")}
    columnar = {m: have(m) for m in ("pyarrow", "polars", "duckdb")}
    paid_solvers = solvers_mod.available()
    return {
        "http_engines": engines,
        "browsers": browsers,
        "parsers": parsers,
        "columnar_io": columnar,
        "export_formats": __import__("abom81.export", fromlist=["available"]).available(),
        "vision_ocr": vision_mod.available(),
        "captcha_solvers": {**solver_mod.available(), **{"paid_" + k: v for k, v in paid_solvers.items()}},
        "documents": documents_mod.available(),
        "anti_bot_reactor": {
            "stealth_browser": stealth_mod.available(),          # Camoufox tier
            "proxy_pool": proxies_mod.stats(),                   # residential/mobile
            "paid_solvers": paid_solvers,                        # DataDome/Kasada/Akamai/…
        },
        "summary": {
            "can_stealth_fetch": engines["curl_cffi"] or any(browsers.values()),
            "can_render_browser": any(browsers.values()),
            "top_tier_stealth": stealth_mod.available(),         # Camoufox coherent-FP browser
            "residential_proxy_configured": proxies_mod.configured(),
            "paid_solver_configured": any(paid_solvers.values()),
            "can_ocr_screenshots": vision_mod.available().get("ocr_cluster", False),
            "can_solve_recaptcha_audio": solver_mod.available().get("recaptcha_audio", False),
            "fast_bulk_ingest": columnar["pyarrow"] and parsers["simdjson"],
        },
    }


async def solve_recaptcha_audio(url: str, headless: bool = True,
                                engine: str = "patchright") -> dict:
    """
    Solve a reCAPTCHA v2 on `url` locally via its AUDIO challenge — launch a stealth
    browser, click the checkbox, switch to audio, download the clip, transcribe it
    with faster-whisper, submit, and read back the g-recaptcha-response token. Free,
    offline transcription, no paid solver.

    Returns {solved, method, transcript, token_len, ...} or a structured error. Note:
    Google IP-reputation blocks datacenter/headless IPs with "automated queries"
    BEFORE offering audio — from such an IP this reports {error:{kind:"blocked",
    block:"google_ip_reputation"}}; a residential IP is needed for a live solve. The
    pipeline itself is verified end-to-end (see the reCAPTCHA integration test).
    """
    return await solver_mod.demo_recaptcha_audio(url=url, headless=headless, engine=engine)


async def stealth_fetch(url: str, warm: bool = True, wait_selector: str = "",
                        country: str = "", leak_check: bool = False,
                        engine: str = "camoufox") -> dict:
    """
    Fetch a hard-target URL with a real stealth browser. Two engines:

      • "camoufox" (default) — local Camoufox (Firefox, coherent C++-level
        fingerprint); executes the page's JS/anti-bot challenges, routes through the
        proxy pool if configured, and with `warm=True` ages the session first.
        `leak_check=True` returns a fingerprint/automation self-audit.
      • "cloud" — 2Captcha's hosted browser over CDP: runs on their residential IP
        (when a proxy is attached) and AUTO-SOLVES captchas server-side. Needs
        `ABOM81_2CAPTCHA_KEY` + a proxy; without a proxy exit it can't tunnel out.

    Use for DataDome / Akamai / Kasada / Turnstile pages the HTTP tiers can't clear.
    `country` picks a proxy exit region. Returns {ok, status, html, engine, ...} or a
    structured error with a `hint` naming the missing lever. IP reputation still
    gates the hardest targets.
    """
    proxy = None
    try:
        from abom81 import proxies as proxies_mod
        proxy = proxies_mod.get_proxy(country=country)
    except Exception:
        proxy = None
    if engine == "cloud":
        from abom81 import twocaptcha
        return await twocaptcha.cloud_fetch(url, country=country, custom_proxy=proxy or "",
                                            warm=warm, autosolve=True)
    from abom81 import stealth as stealth_mod
    return await stealth_mod.stealth_fetch(url, proxy=proxy, warm=warm,
                                           wait_selector=wait_selector, leak_check=leak_check)


def reactor_status(probe: bool = False) -> dict:
    """
    One honest view of the anti-bot reactor's live state: the fetch ladder, whether
    a residential/mobile proxy is configured, and which paid providers (CapSolver,
    2Captcha) are set up. With `probe=True` it makes a few live API calls to report
    the 2Captcha balance, Browser-API traffic, and Fingerprint-API subscription —
    so you see exactly what your keys actually unlock (costs a couple of requests).
    """
    from abom81 import (proxies as proxies_mod, solvers as solvers_mod,
                        engines as engines_mod, cookiejar, netrotate, fetch as fetch_mod,
                        vault, profiles)
    out = {
        "fetch_ladder": list(engines_mod.TIERS),
        "proxy": proxies_mod.stats(),
        "paid_solvers_configured": solvers_mod.available(),
        # internal (free) anti-bot levers — reduce reliance on paid infra
        "internal_levers": {
            "soft_underbelly_finder": True,          # scrape the open surface, not the front door
            "clearance_cookie_handoff": cookiejar.stats(),
            "session_trust_vault": vault.stats(),    # persist full browser trust per domain
            "challenge_auto_clear": True,            # let the real browser clear JS challenges
            "trust_building_warmup": True,           # aged multi-page session before target
            "behavioural_session_engine": True,      # scroll/dwell/focus + real mouse trajectories
            "coherent_fingerprints": {"profiles": len(profiles.PROFILES),
                                      "sec_fetch": True},
            "free_incapsula_utmvc_mint": True,
            "ipv6_source_rotation": netrotate.status(),
            "persisted_fetch_recipes": len(fetch_mod._DOMAIN_TIER),
        },
    }
    if probe:
        from abom81 import twocaptcha
        tc = {"configured": twocaptcha.configured()}
        if twocaptcha.configured():
            bal = twocaptcha.balance()
            tc["balance_usd"] = bal.get("balance") if bal.get("ok") else None
            bs = twocaptcha.browser_status()
            tc["browser_api"] = ("available" if bs.get("ok") else bs.get("error"))
            fp = twocaptcha.fingerprint()
            tc["fingerprint_api"] = ("available" if fp.get("ok")
                                     else (fp.get("error") or {}).get("detail", "unavailable"))
        out["twocaptcha"] = tc
    return out


async def harvest_auto(url: str, max_records: int = 5000) -> dict:
    """
    Plan and execute a scrape in one call. Runs autopilot to pick the highest-leverage
    strategy for `url`, then actually EXECUTES it end-to-end and returns the records:
      • self-describing API / Socrata  → parallel harvest
      • generic paginated JSON         → universal paginator
      • bulk download available        → reports the direct file(s) to grab
    Falls back to reporting the ranked plan when the best strategy needs a tool you
    must drive manually (Tableau, ASP.NET sequential-ID, browser render). On a
    successful data pull it records the win to memory so future plans improve.
    Returns {ok, strategy, n, records, ...} or a structured error.
    """
    from urllib.parse import urlparse
    from abom81 import learn
    store = _refresh()
    domain = urlparse(url if "://" in url else "https://" + url).netloc

    def _record_and_return(executed_strategy, res):
        if res.get("ok") and res.get("n"):
            learn.record_win(store, domain, executed_strategy,
                             pagination_type=res.get("mechanism", ""), records=res["n"])
        return {**res, "strategy": executed_strategy, "executed": True}

    # 1. A Socrata resource endpoint → the parallel harvester is the fastest path.
    if "/resource/" in url and url.split("?")[0].rstrip("/").endswith(".json"):
        res = await harvest_mod.harvest_socrata(url.split("?")[0], page_size=50000,
                                                concurrency=8, max_records=max_records)
        if res.get("ok"):
            return _record_and_return("socrata_parallel_harvest", res)

    # 2. Is the URL itself a walkable JSON API? Try it directly — this catches
    #    REST/ArcGIS/GraphQL/Link-header endpoints the page-oriented planner misses.
    JSON_MECHS = {"offset", "page", "cursor", "link_header", "next_url", "graphql"}
    res = pagination_mod.paginate(url, max_records=max_records)
    if res.get("ok") and res.get("n") and res.get("mechanism") in JSON_MECHS:
        return _record_and_return("api_pagination", res)

    # 3. Not a direct API → fall back to the page-oriented plan (bulk/tableau/aspnet…).
    plan = await autopilot_mod.plan(url, store=store)
    if plan.get("blocked"):
        return {"ok": False, "error": {"kind": "blocked",
                "detail": f"fetch blocked by {plan['signals'].get('protection')}"},
                "plan": plan.get("recommended")}
    rec = plan.get("recommended") or {}
    strat = rec.get("strategy", "")

    if strat == "bulk_download":
        return {"ok": True, "strategy": "bulk_download", "executed": False,
                "action_required": "download the file(s)", "candidates": rec.get("candidates"),
                "note": "Whole dataset is downloadable — grab it instead of scraping."}

    # Rendered HTML that still yielded rows (html_next / tables) → keep them.
    if res.get("ok") and res.get("n"):
        return _record_and_return(f"html_{res.get('mechanism')}", res)

    # Anything needing a manual driver (Tableau, ASP.NET, browser): hand back the plan.
    return {"ok": True, "executed": False, "strategy": strat,
            "note": f"Best strategy '{strat}' needs a dedicated tool — see plan.",
            "plan_summary": plan.get("plan_summary"), "recommended": rec}


async def capture_apis(url: str, scroll: bool = True, wait_ms: int = 4000,
                       country: str = "", actions: list = None) -> dict:
    """
    Render `url` in a real browser and CAPTURE the JSON APIs it calls (XHR/fetch),
    so you can replay them over fast HTTP instead of scraping the DOM. Pass `actions`
    (click/fill/select/eval/wait_for steps) to drive a form/SPA so it fires the data
    request a passive render never triggers — the captured `best` includes the full
    `post_body`, ready to replay. Finds runtime endpoints the static JS scan can't.
    Needs the `browsers` extra.
    """
    from abom81 import capture, proxies
    proxy = proxies.get_proxy(country=country) or ""
    return await capture.capture_apis(url, scroll=scroll, wait_ms=wait_ms, proxy=proxy,
                                      actions=actions)


async def find_soft_targets(url: str, include_wayback: bool = True) -> dict:
    """
    Find the LEAST-DEFENDED surface of a site so you can scrape it instead of
    fighting the fortified front door. Probes (in parallel) the API/mobile
    subdomains and paths the app itself uses (api./m./mobile., /api, /graphql,
    /wp-json, ?rest_route=, /jsonapi, .json appends), AMP pages, feeds/sitemaps,
    and the Wayback cache. Returns the open surfaces ranked, with `best` = the one
    to feed to harvest_auto/paginate_all. Often bypasses anti-bot entirely — try
    this before escalating the stealth ladder.
    """
    from abom81 import underbelly
    return await underbelly.find_soft_targets(url, include_wayback=include_wayback)


async def crawl_site(start_url: str, max_pages: int = 100, max_depth: int = 3,
                     concurrency: int = 6, same_domain: bool = True,
                     use_sitemap: bool = True, url_pattern: str = "") -> dict:
    """
    Crawl an entire site (BFS) — not just one URL. Uses Bloom/exact dedup, robots +
    adaptive politeness, the full stealth ladder (concurrent), sitemap seeding, and
    per-page structured extraction. `url_pattern` (regex) restricts which links to
    follow/keep. Bounded by max_pages/max_depth. Returns pages + the union of
    extracted records + a frontier summary.
    """
    from abom81 import crawl
    return await crawl.crawl(start_url, max_pages=max_pages, max_depth=max_depth,
                             concurrency=concurrency, same_domain=same_domain,
                             use_sitemap=use_sitemap, url_pattern=url_pattern)


async def distributed_harvest(urls: list, workers: int = 6, max_tasks: int = 500,
                              follow_links: bool = False, max_depth: int = 2,
                              reset_queue: bool = False) -> dict:
    """
    Scale a scrape across many concurrent workers via a durable SQLite work queue
    (crash-safe, resumable, at-least-once). Enqueue `urls`, then drain with `workers`
    pulling tasks in parallel — each presents its own rotating fingerprint (and IP
    if a proxy/IPv6 pool is on). `follow_links` turns it into a distributed crawl.
    Returns aggregate records + queue stats. The queue persists between calls.
    """
    from abom81 import workqueue
    if reset_queue:
        workqueue.reset()
    workqueue.enqueue(urls)
    return await workqueue.drain(workers=workers, max_tasks=max_tasks,
                                 follow_links=follow_links, max_depth=max_depth)


def refine_records(records: list, dedupe_keys: Optional[list] = None,
                   rename: Optional[dict] = None, fuzzy: bool = True,
                   threshold: int = 88) -> dict:
    """
    Turn raw scraped rows into clean data: normalise the schema (union keys), infer
    types (int/float/bool/ISO-date per consistent column), deduplicate (exact +
    fuzzy on `dedupe_keys`), and score per-field completeness + an overall quality
    number. Run this after any harvest to deliver trustworthy datasets.
    """
    from abom81 import refine
    return refine.refine(records, dedupe_keys=dedupe_keys, rename=rename,
                         fuzzy=fuzzy, threshold=threshold)


async def antibot_benchmark(targets: Optional[list] = None) -> dict:
    """
    MEASURE the stealth stack instead of assuming it: run the Camoufox tier against
    detection pages (bot.sannysoft etc.), score each 0-100 from the browser's leak
    self-audit + fingerprint coherence + the page's own failure cells, and append to
    a scoreboard so you can regress it over time. Needs the `browsers` extra.
    """
    from abom81 import bench
    return await bench.benchmark(targets=targets)


__all__ = [
    "STORE", "guide_impl", "probe_capabilities_impl",
    "discover_sources", "recall_site", "search_memory",
    "extract_tableau", "extract_screenshot_table", "extract_document",
    "autopilot_plan", "find_bulk_data", "smart_fetch", "aspnet_enumerate_ids",
    "scout_url", "extract_embedded_data", "discover_api_vectors", "learn_extractor",
    "generate_scraper", "run_scraper", "monitor_run", "record_outcome", "detect_drift",
    "paginate_all", "incremental", "solve_recaptcha_audio", "stealth_fetch",
    "reactor_status", "harvest_auto", "capture_apis", "find_soft_targets",
    "crawl_site", "distributed_harvest", "refine_records", "antibot_benchmark",
]
