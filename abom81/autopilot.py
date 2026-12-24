"""
Autopilot — one call that plans a scrape end-to-end.
====================================================
Turns the 50-tool toolkit into a single intelligent pipeline. Given a URL, it:

  1. FETCH        — smart_fetch, auto-escalating stealth (httpx→curl_cffi→Camoufox)
  2. IDENTIFY     — detect protection, platform, ASP.NET, Tableau, SPA, tables/APIs
  3. FIND BULK    — check if the whole dataset is downloadable first (skip scraping)
  4. PICK STRATEGY— rank by leverage:
        bulk_download > open_data_api > reverse_engineered_api > embedded_state >
        sequential_id (ASP.NET) > api_pagination > selectorless_dom > prefix_enum
  5. PLAN         — emit a concrete, ordered harvest plan the AI (or a runner) executes

This is a PLANNER, not a blind auto-runner: it returns the plan + the single best
next action, so the driving AI stays in control and heavy harvests are explicit.
Deterministic. No LLM.
"""

from __future__ import annotations

from urllib.parse import urlparse

from abom81 import fetch as fetch_mod
from abom81 import bulkdata, aspnet, embedded, structured, api_discovery


async def plan(url: str, store=None) -> dict:
    """
    Analyze `url` and return a ranked, concrete harvest plan.

    If `store` (a MemoryStore) is given, prior wins on this domain / platform /
    semantically-similar domains are folded in as leverage boosts — so the planner
    learns and improves every run (prior-win guidance consumed here).
    """
    parsed = urlparse(url if "://" in url else "https://" + url)
    domain = parsed.netloc

    report = {"url": url, "domain": domain, "signals": {}, "strategies": [],
              "recommended": None, "blocked": False}

    # 1. FETCH (auto-stealth)
    res = fetch_mod.smart_fetch(url)
    report["fetch"] = res.as_dict()
    html = res.html
    if not res.ok():
        report["blocked"] = True
        report["signals"]["protection"] = res.protection
        report["strategies"].append({
            "strategy": "unblock", "leverage": 10,
            "why": f"Blocked by {res.protection}. Escalate: Camoufox (installed) or "
                   "enable a residential_proxy (ABOM81_PROXY), then re-plan.",
        })
        report["recommended"] = report["strategies"][0]
        return report

    engine = res.engine
    sig = report["signals"]

    # 2. IDENTIFY signals (deterministic, from the fetched HTML)
    sig["fetched_via"] = engine
    sig["is_aspnet"] = aspnet.is_aspnet(html)
    low = html.lower()
    sig["is_tableau"] = "tableau" in low and ("vizql" in low or "tsconfigcontainer" in low)
    sig["is_spa"] = len(html) < 2000 and ("__next_data__" in low or "root" in low or "app" in low)
    emb = embedded.extract(html)
    sig["embedded_record_sets"] = len(emb.get("record_sets", []))
    sig["embedded_total"] = emb.get("total_records", 0)
    struct = structured.harvest(html, base_url=url)
    sig["schema_org_types"] = struct.get("schema_types", [])[:6]
    sig["has_tables"] = "<table" in low

    # 3. FIND BULK (skip scraping if the DB is downloadable)
    try:
        bulk = await bulkdata.find_bulk_data(url)
        sig["bulk_found"] = bulk.get("found_bulk")
        bulk_candidates = bulk.get("candidates", [])[:5]
    except Exception:
        bulk_candidates = []
        sig["bulk_found"] = False

    # 4. RANK STRATEGIES by leverage
    strategies = []

    if bulk_candidates:
        strategies.append({
            "strategy": "bulk_download", "leverage": 10,
            "why": "The whole dataset appears downloadable — get the file instead of scraping.",
            "candidates": bulk_candidates,
            "next_tool": "find_bulk_data / direct download",
        })

    # open-data / reverse-engineerable API
    try:
        vectors = await api_discovery.discover_all(url)
        sig["api_vectors"] = vectors.get("vectors_found", [])
        if vectors.get("vectors_found"):
            strategies.append({
                "strategy": "self_describing_api", "leverage": 9,
                "why": f"Self-describing API(s) found: {vectors['vectors_found']}. Pull JSON directly.",
                "detail": {k: vectors[k] for k in ("graphql", "openapi", "cms") if vectors.get(k)},
                "next_tool": "discover_api_vectors / ckan_search / harvest_socrata_parallel",
            })
    except Exception:
        sig["api_vectors"] = []

    if sig["embedded_record_sets"]:
        strategies.append({
            "strategy": "embedded_state", "leverage": 8,
            "why": f"{sig['embedded_total']} records embedded in page JSON "
                   "(__NEXT_DATA__/Apollo/etc.) — free, no API RE needed.",
            "next_tool": "extract_embedded_data",
        })

    if sig["is_tableau"]:
        strategies.append({
            "strategy": "tableau_vizql", "leverage": 8,
            "why": "Tableau viz — pull underlying data via vizql (tableau_discover then extract_tableau).",
            "next_tool": "tableau_discover / extract_tableau",
        })

    if sig["is_aspnet"]:
        a = aspnet.analyze(html, url)
        sig["aspnet"] = {"strategies": a["strategies"],
                         "sequential_id_inputs": a["sequential_id_inputs"],
                         "pagesize_field": a["pagesize_field"]}
        lev = 7 if a["sequential_id_inputs"] else 5
        strategies.append({
            "strategy": "aspnet_" + a["strategies"][0], "leverage": lev,
            "why": ("Sequential entity-ID enumeration beats name-prefix combinatorics — "
                    "no dedup, complete." if a["sequential_id_inputs"]
                    else "ASP.NET postback pagination + page-size override."),
            "hooks": sig["aspnet"],
            "next_tool": "aspnet_enumerate_ids / aspnet_analyze",
        })

    if struct.get("schema_types"):
        strategies.append({
            "strategy": "schema_org", "leverage": 6,
            "why": f"schema.org data embedded ({sig['schema_org_types']}).",
            "next_tool": "harvest_structured",
        })

    if sig["has_tables"]:
        strategies.append({
            "strategy": "selectorless_dom", "leverage": 4,
            "why": "HTML tables present — selectorless structural extraction.",
            "next_tool": "learn_extractor",
        })

    # Last resort: if the page renders but exposes no structured vector,
    # screenshot it and read the data with the vision pipeline (OCR → VLM if
    # installed). Works on canvas/image/obfuscated UIs nothing else can parse.
    if not any(s["leverage"] >= 4 for s in strategies) and len(html) > 500:
        strategies.append({
            "strategy": "vlm_screenshot", "leverage": 3,
            "why": "No structured vector — render + screenshot the data and extract "
                   "it visually (deterministic OCR, or a local VLM if installed).",
            "next_tool": "extract_screenshot_table (vision.screenshot_to_table)",
        })

    if not strategies:
        strategies.append({
            "strategy": "recon_more", "leverage": 2,
            "why": "No high-leverage vector detected — deep-capture the site in the "
                   "extension or check for a search form (decode_search_form).",
            "next_tool": "scout_url / decode_search_form",
        })

    # Fold in what we've LEARNED: boost strategies that won here / on this platform
    # / on semantically-similar domains. This is the read side of the feedback loop.
    if store is not None:
        try:
            from abom81 import learn
            plat = ""
            if sig.get("is_aspnet"):
                plat = "aspnet"
            elif sig.get("is_tableau"):
                plat = "tableau"
            g = learn.prior_guidance(store, domain, platform=plat)
            boosts = g.get("boosts", {})
            if boosts:
                for s in strategies:
                    b = boosts.get(s["strategy"], 0.0)
                    if b:
                        s["leverage"] = round(s["leverage"] + b, 2)
                        s["learned_boost"] = b
                report["learned"] = {"boosts": boosts, "evidence": g.get("evidence", [])[:5]}
        except Exception as e:
            report["learned_error"] = str(e)

    strategies.sort(key=lambda s: s["leverage"], reverse=True)
    report["strategies"] = strategies
    report["recommended"] = strategies[0]
    report["plan_summary"] = " → ".join(s["strategy"] for s in strategies[:4])
    return report
