#!/usr/bin/env python3
"""
Abom81 Scraper — MCP Server (thin registration layer).
======================================================
Exposes the AI-agnostic Abom81 Scraper toolbox over MCP as **11 mode-based
supertools**. This file is registration only: it wires the FastMCP tools to the
plain functions in `abom81.mcp_helpers`, which hold the real work.

Design principle: this server never calls an LLM. It is driven by an AI client
that does the reasoning; every tool is deterministic and reports why it failed
(`network` / `blocked` / `rate_limited` / `parse` / …) rather than returning
nothing.

    research ─► pull ─► build(op=record)      # find a way in, get data, learn
        ▲          │
        │          ▼
    maintain ◄─ session   (browser earns trust once → HTTP harvests cheap)

The supertools: guide, probe_capabilities, research, pull, fetch, crawl, extract,
session, build, prove, maintain. Call `guide` first for the live map.
"""

from __future__ import annotations

from typing import Optional

from mcp.server.fastmcp import FastMCP

# All the internal helpers (one per intent) live in mcp_helpers; the supertools
# dispatch to them by bare name. Imported explicitly so they're reachable as
# `mcp_server.<name>` for tests/reuse and so the dependency is legible.
from abom81.mcp_helpers import (  # noqa: F401
    guide_impl, probe_capabilities_impl,
    discover_sources, recall_site, search_memory,
    extract_tableau, extract_screenshot_table, extract_document,
    autopilot_plan, find_bulk_data, smart_fetch, aspnet_enumerate_ids,
    scout_url, extract_embedded_data, discover_api_vectors, learn_extractor,
    generate_scraper, run_scraper, monitor_run, record_outcome, detect_drift,
    paginate_all, incremental, solve_recaptcha_audio, stealth_fetch,
    reactor_status, harvest_auto, capture_apis, find_soft_targets,
    crawl_site, distributed_harvest, refine_records, antibot_benchmark,
)

mcp = FastMCP("abom81-scraper")


@mcp.tool()
def guide(topic: str = "") -> dict:
    """
    Orientation for driving this toolbox — the 11 supertools grouped by intent,
    the common workflows, and the honest limits. Call this first on an unfamiliar
    task. `topic` focuses the answer: "antibot" | "extract" | "discover" |
    "session" | "workflow".
    """
    return guide_impl(topic)


@mcp.tool()
def probe_capabilities() -> dict:
    """
    Report what's ACTUALLY installed here (HTTP/stealth engines, browsers, parsers,
    OCR, the reCAPTCHA-audio solver, columnar I/O) so you know which tools are fully
    powered vs need an optional extra. Call this first when a run might need a
    browser, OCR, or CAPTCHA solving.
    """
    return probe_capabilities_impl()


# ═══════════════════════════════════════════════════════════════════════════
# SUPERTOOLS — the agent surface. One tool per intent, mode-based. The functions
# above are internal helpers these dispatch to (still importable from Python).
# ═══════════════════════════════════════════════════════════════════════════

@mcp.tool()
async def research(target: str, mode: str = "auto", sources: Optional[list] = None,
                   per_source: int = 25, include_wayback: bool = True,
                   scroll: bool = True, wait_ms: int = 4000, country: str = "",
                   actions: Optional[list] = None) -> dict:
    """
    Find a way into a target. Modes:
      • sources     — discover open-data endpoints for a TOPIC (Socrata/ArcGIS/ODS)
      • soft        — least-defended surface of a SITE (mobile/api/wp-json/AMP/feed/cache); try before fighting anti-bot
      • api_vectors — a site's hidden JSON/GraphQL/REST/sitemap/feed endpoints
      • bulk        — is the WHOLE dataset downloadable? (skip scraping entirely)
      • capture     — render the SPA once and capture its XHR/JSON APIs to replay fast (needs browsers).
                      Pass `actions` (click/fill/select/eval/wait_for steps) to drive a form/SPA so the
                      data request actually fires — the captured `best` carries the full replayable post_body.
      • scout       — server-side recon of one URL (platform, anti-bot, tables, forms, pagination)
      • auto (default) — scout a URL, or discover_sources for a plain topic
    `target` is a topic (sources) or a URL (everything else).
    """
    if mode == "auto":
        mode = "scout" if target.strip().lower().startswith("http") else "sources"
    if mode == "sources":
        return await discover_sources(target, sources=sources, per_source=per_source)
    if mode == "soft":
        return await find_soft_targets(target, include_wayback=include_wayback)
    if mode == "api_vectors":
        return await discover_api_vectors(target)
    if mode == "bulk":
        return await find_bulk_data(target)
    if mode == "capture":
        return await capture_apis(target, scroll=scroll, wait_ms=wait_ms,
                                  country=country, actions=actions)
    if mode == "scout":
        return await scout_url(target)
    from abom81 import errors
    return errors.error("config", f"unknown mode '{mode}'",
                        hint="sources|soft|api_vectors|bulk|capture|scout")


@mcp.tool()
async def pull(url: str, mode: str = "auto", max_records: int = 5000,
               page_size: int = 1000, max_pages: int = 1000, dry_run: bool = False,
               op: str = "deltas", name: str = "", records: Optional[list] = None,
               key_field: str = "", field: str = "", socrata_date_field: str = "",
               out: str = "", fmt: str = "auto") -> dict:
    """
    Get the data. Every result carries a `cost` envelope (browser_sec, http_requests,
    solver_usd) and, on a win, banks session trust so later pulls go over cheap HTTP.
    Modes:
      • auto (default) — plan AND execute: routes Socrata / REST / GraphQL / paginate
      • plan           — rank strategies for the URL without executing (uses prior wins)
      • paginate       — walk every page of a known paginated source (dry_run just detects)
      • incremental    — only what changed: op=deltas|conditional|watermark
    Set `out` to a file path to write the harvested rows straight to disk — format from
    the extension or `fmt` (csv|tsv|json|jsonl|parquet|xlsx). Budgets: set
    ABOM81_MAX_BROWSER_SEC / ABOM81_MAX_SOLVER_USD to cap spend (structured error on trip).
    """
    from abom81 import cost, session as _sess, errors
    if mode == "plan":
        return await autopilot_plan(url)
    if mode == "incremental":
        return incremental(op, name=name, url=url, records=records,
                           key_field=key_field, field=field,
                           socrata_date_field=socrata_date_field)
    try:
        with cost.measure() as meter:
            if mode == "paginate":
                res = paginate_all(url, page_size=page_size, max_pages=max_pages,
                                   max_records=max_records, dry_run=dry_run)
            elif mode == "auto":
                res = await harvest_auto(url, max_records=max_records)
            else:
                return errors.error("config", f"unknown mode '{mode}'",
                                    hint="auto|plan|paginate|incremental")
    except cost.BudgetExceeded as be:
        return be.as_error()
    if isinstance(res, dict):
        res["cost"] = meter.envelope()
        if res.get("ok") and res.get("n"):
            _sess.record_success(url, engine=res.get("engine", res.get("strategy", "")),
                                 n=res.get("n", 0))
        if out and res.get("records"):
            from abom81 import export
            res["export"] = export.export_records(res["records"], out, fmt)
    return res


@mcp.tool()
async def fetch(url: str, mode: str = "smart", warm: bool = True,
                wait_selector: str = "", country: str = "", leak_check: bool = False) -> dict:
    """
    Fetch one hard URL through the stealth ladder, with a `cost` envelope attached.
    Modes:
      • smart (default) — auto-escalate httpx→curl_cffi→rnet→scrapling→Camoufox on a block
      • stealth         — go straight to the Camoufox browser (+proxy, warming, leak_check)
      • cloud           — 2Captcha hosted browser over CDP (needs ABOM81_2CAPTCHA_KEY + proxy)
      • captcha         — solve a reCAPTCHA v2 on the page locally (audio→whisper, image→ONNX);
                          free, no paid solver. IP reputation still gates Google from datacenter IPs.
    Session trust earned by a browser clear is banked so subsequent pulls use cheap HTTP.
    """
    from abom81 import cost, errors
    try:
        with cost.measure() as meter:
            if mode == "smart":
                res = smart_fetch(url)
            elif mode in ("stealth", "cloud"):
                res = await stealth_fetch(url, warm=warm, wait_selector=wait_selector,
                                          country=country, leak_check=leak_check,
                                          engine="cloud" if mode == "cloud" else "camoufox")
            elif mode == "captcha":
                res = await solve_recaptcha_audio(url)
            else:
                return errors.error("config", f"unknown mode '{mode}'",
                                    hint="smart|stealth|cloud|captcha")
    except cost.BudgetExceeded as be:
        return be.as_error()
    if isinstance(res, dict):
        res["cost"] = meter.envelope()
    return res


@mcp.tool()
async def crawl(start_url: str = "", mode: str = "site", max_pages: int = 100,
                max_depth: int = 3, concurrency: int = 6, same_domain: bool = True,
                use_sitemap: bool = True, url_pattern: str = "",
                urls: Optional[list] = None, workers: int = 6, max_tasks: int = 500,
                follow_links: bool = False, reset_queue: bool = False,
                out: str = "", fmt: str = "auto") -> dict:
    """
    Crawl many URLs, with a `cost` envelope. Modes:
      • site (default) — BFS-crawl one site (dedup + robots + politeness + per-page extraction)
      • distributed    — drain `urls` across `workers` via a durable, resumable SQLite queue
    Set `out` to write the union of extracted rows to a file (csv|tsv|json|jsonl|parquet|xlsx).
    """
    from abom81 import cost, errors
    try:
        with cost.measure() as meter:
            if mode == "site":
                res = await crawl_site(start_url, max_pages=max_pages, max_depth=max_depth,
                                       concurrency=concurrency, same_domain=same_domain,
                                       use_sitemap=use_sitemap, url_pattern=url_pattern)
            elif mode == "distributed":
                res = await distributed_harvest(urls or [], workers=workers,
                                                max_tasks=max_tasks, follow_links=follow_links,
                                                max_depth=max_depth, reset_queue=reset_queue)
            else:
                return errors.error("config", f"unknown mode '{mode}'", hint="site|distributed")
    except cost.BudgetExceeded as be:
        return be.as_error()
    if isinstance(res, dict):
        res["cost"] = meter.envelope()
        if out and res.get("records"):
            from abom81 import export
            res["export"] = export.export_records(res["records"], out, fmt)
    return res


@mcp.tool()
async def extract(source: str = "", mode: str = "embedded", html: str = "",
                  worksheet: str = "", dashboard: str = "", state: str = "",
                  parameters: Optional[dict] = None, full: bool = False,
                  partition_fields: Optional[list] = None, engine: str = "auto",
                  ocr: str = "auto", max_pages: int = 0, examples: Optional[list] = None,
                  domain: str = "", save: bool = True,
                  detail_url_template: str = "", sample_ids: Optional[list] = None,
                  start: int = 0, end: int = 0, concurrency: int = 8,
                  records: Optional[list] = None, dedupe_keys: Optional[list] = None,
                  rename: Optional[dict] = None, fuzzy: bool = True, threshold: int = 88,
                  out: str = "", fmt: str = "auto") -> dict:
    """
    Turn a page or file into clean rows. `source` is a URL/path (or pass `html`). Modes:
      • embedded     — records hydrated in page JSON (__NEXT_DATA__, Apollo, Redux…)
      • tableau      — a Tableau viz via vizql (worksheet/dashboard/parameters/full)
      • screenshot   — OCR a table out of a screenshot (path in `source`)
      • document     — tables/fields out of a PDF/image (path in `source`)
      • selectorless — learn a reusable, redesign-proof extraction rule (optional `examples`)
      • aspnet       — walk an ASP.NET sequential-ID space (detail_url_template + sample_ids + start/end)
      • refine       — clean a `records` list: dedupe + type-infer + schema union + quality score
      • export       — write `records` to `out` (path). Format from the extension or `fmt`:
                       csv | tsv | json | jsonl | parquet | xlsx. Streams big sets; xlsx
                       auto-splits past Excel's 1,048,576-row limit.
    """
    from abom81 import errors
    if mode == "export":
        from abom81 import export
        if not out:
            return errors.error("config", "export needs `out` (a file path)",
                                hint="extract(mode='export', records=[...], out='data.parquet')")
        return export.export_records(records or [], out, fmt)
    if mode == "embedded":
        return await extract_embedded_data(url=source, html=html)
    if mode == "tableau":
        return await extract_tableau(source, worksheet=worksheet, dashboard=dashboard,
                                     parameters=parameters, state=state, full=full,
                                     partition_fields=partition_fields)
    if mode == "screenshot":
        return extract_screenshot_table(source, engine=engine)
    if mode == "document":
        return extract_document(source, ocr=ocr, max_pages=max_pages)
    if mode in ("selectorless", "learn"):
        return await learn_extractor(url=source, html=html, examples=examples,
                                     domain=domain, save=save)
    if mode == "aspnet":
        return await aspnet_enumerate_ids(detail_url_template, sample_ids or [],
                                          start, end, concurrency=concurrency)
    if mode == "refine":
        return refine_records(records or [], dedupe_keys=dedupe_keys, rename=rename,
                              fuzzy=fuzzy, threshold=threshold)
    if mode == "merge":
        # Consolidate multiple lead files into one enriched master sheet. `source` is
        # a folder OR pass `records` as a list of file paths; `domain` names the base
        # (lead) file; `out` writes the master (csv/xlsx/parquet). `threshold` is the
        # name-match cutoff.
        from abom81 import merge as _merge
        inputs = records if records else (source or "")
        return _merge.merge_leads(inputs, out=out, fmt=fmt, primary=domain,
                                  first_threshold=threshold)
    return errors.error("config", f"unknown mode '{mode}'",
                        hint="embedded|tableau|screenshot|document|selectorless|aspnet|refine|export|merge")


@mcp.tool()
async def session(op: str = "status", domain: str = "", url: str = "",
                  probe: bool = False) -> dict:
    """
    The trust economy: a browser earns a site's trust ONCE (clears the challenge,
    banks cookies + storage_state), then every later page is pulled over cheap HTTP
    until the trust dies. Ops:
      • status (default) — one domain's trust, or a fleet-wide summary (vault/clearance/recipes)
      • get              — the composed trust view for a domain
      • refresh          — re-mint a domain's session in a real browser (needs browsers extra)
      • clear            — forget trust for a domain (or all)
      • reactor          — the anti-bot reactor's live state (ladder/proxy/solvers; probe=True hits paid APIs)
    """
    from abom81 import session as _sess, errors
    if op == "status":
        return _sess.status(domain)
    if op == "get":
        return {"ok": True, **_sess.get(domain or url)}
    if op == "refresh":
        return await _sess.refresh(url or domain)
    if op == "clear":
        return _sess.clear(domain)
    if op == "reactor":
        return reactor_status(probe=probe)
    return errors.error("config", f"unknown op '{op}'", hint="status|get|refresh|clear|reactor")


@mcp.tool()
async def build(op: str = "generate", blueprint: Optional[dict] = None, scraper: str = "",
                test: bool = True, limit: int = 0, healing: bool = False, engine: str = "",
                pacing: str = "", domain: str = "", strategy: str = "", success: bool = False,
                records: int = 0, error: str = "", url: str = "", recipe: Optional[dict] = None,
                recipe_id: str = "", geo: Optional[dict] = None, out: str = "") -> dict:
    """
    Standalone scrapers + the recipe book (compose the toolbox like Lego). Ops:
      • generate    — render a deployable scraper (+requirements, README, Dockerfile, GH Action) from `blueprint`
      • run         — run + validate a scraper (healing=True escalates engines on failure)
      • record      — write an outcome into memory so future plans improve
      • bricks      — the brick catalog: every capability by slot (antibot/coverage/fetch/extract/finish)
      • recipe      — recommend a recipe for a site: pass `url` (auto-scouts) or a scout dict in `blueprint`;
                      maps protection→antibot brick, data-shape→coverage/transport, plus geo/export finish.
                      Optional `geo` (e.g. {"county":"Clark","cities":[...]}) and `out` (file path).
      • run_recipe  — execute a recipe: pass a `recipe` dict or a saved `recipe_id`. Every brick's rows
                      flow through the finish chain (geo_filter/dedupe/export); returns rows + cost + steps.
      • save_recipe — persist a `recipe` dict (needs an id); recipes — list saved recipes.
    """
    from abom81 import errors, recipe as _r, bricks as _b
    if op == "generate":
        return generate_scraper(blueprint or {})
    if op == "run":
        return run_scraper(scraper=scraper, test=test, limit=limit, domain=domain,
                           strategy=strategy, engine=engine, pacing=pacing,
                           healing=healing, blueprint=blueprint)
    if op == "record":
        return record_outcome(domain, strategy, success, records=records, error=error)
    if op == "bricks":
        return {"ok": True, "bricks": _b.catalog()}
    if op == "recipe":
        scout = blueprint or {}
        if url and not scout:
            scout = await scout_url(url)
        return {"ok": True, "recipe": _r.recommend(scout=scout, target_url=url, geo=geo, out=out)}
    if op == "save_recipe":
        return _r.save_recipe(recipe or {})
    if op == "recipes":
        return {"ok": True, "recipes": _r.list_recipes()}
    if op == "run_recipe":
        rec = recipe or _r.load_recipe(recipe_id)
        if not rec:
            return errors.error("config", "provide a `recipe` dict or a saved `recipe_id`")
        return await _r.run(rec)
    return errors.error("config", f"unknown op '{op}'",
                        hint="generate|run|record|bricks|recipe|run_recipe|save_recipe|recipes")


@mcp.tool()
async def prove(mode: str = "corpus", corpus_mode: str = "offline",
                tiers: Optional[list] = None, limit: int = 0, smoke: bool = False,
                targets: Optional[list] = None) -> dict:
    """
    Measure reality, don't assume it. Modes:
      • corpus (default) — run the golden target corpus. corpus_mode=offline validates
        schema + dry routing (no network, fast, CI default); corpus_mode=live actually
        pulls, asserts min_rows, attaches a cost envelope, and SKIPS (not fails) on
        block/network. `tiers` filters open|api_hidden|soft|hard; `smoke=True` runs
        only the curated, reliable subset (fast live check).
      • battery — score the stealth stack against detection pages (0-100), per-run screenshots
      • history — recent corpus + battery scoreboard runs (latest summarized: pass/skip/fail by tier + avg cost)
    """
    from abom81 import proof as _proof, errors
    if mode == "corpus":
        return await _proof.run_corpus(mode=corpus_mode, tiers=tiers, limit=limit, smoke=smoke)
    if mode == "battery":
        return await antibot_benchmark(targets=targets)
    if mode == "history":
        from abom81 import bench
        return {"ok": True, "corpus": _proof.history(), "battery": bench.history()}
    return errors.error("config", f"unknown mode '{mode}'", hint="corpus|battery|history")


@mcp.tool()
async def maintain(op: str = "drift", domain: str = "", url: str = "", scraper: str = "",
                   limit: int = 0, key_field: str = "", webhook: str = "",
                   query: str = "", search_mode: str = "filter", platform: str = "",
                   anti_bot: str = "", min_success: float = 0.0,
                   has_scraper: Optional[bool] = None, similar_to: str = "") -> dict:
    """
    Keep a working scrape working, and mine memory. Ops:
      • drift   — has the site changed since we recorded it? emits a repair brief (url to auto-scout)
      • monitor — run a scraper and diff rows vs the last snapshot (+optional webhook on change)
      • recall  — everything memory knows about one domain
      • search  — find known sites: search_mode=filter|semantic|similar
    """
    from abom81 import errors
    if op == "drift":
        return await detect_drift(domain, url=url)
    if op == "monitor":
        return monitor_run(scraper, domain=domain, limit=limit, key_field=key_field,
                           webhook=webhook)
    if op == "recall":
        return recall_site(domain)
    if op == "search":
        return search_memory(query=query, mode=search_mode, limit=limit or 25,
                             platform=platform, anti_bot=anti_bot, min_success=min_success,
                             has_scraper=has_scraper, similar_to=similar_to)
    return errors.error("config", f"unknown op '{op}'", hint="drift|monitor|recall|search")


def main():
    mcp.run()


if __name__ == "__main__":
    main()
