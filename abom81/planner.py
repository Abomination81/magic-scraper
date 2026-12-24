"""
Planner — assembles everything the driving AI needs to design a scraper.
=======================================================================
This module does NO reasoning of its own beyond deterministic heuristics.
It gathers memory + arsenal + similar-site evidence into one rich "planning
context" bundle, and defines the blueprint schema the AI fills in.

The AI (Claude / GPT / whatever drives the MCP) is the architect.
This module is the architect's desk: every reference laid out, ready.
"""

from __future__ import annotations

from typing import Optional
from dataclasses import asdict

from abom81.memory import MemoryStore
from abom81 import arsenal


# The schema the driving AI is asked to produce. Kept here as the single
# source of truth, surfaced to the AI via the MCP so it knows the shape.
BLUEPRINT_SCHEMA = {
    "domain": "str — target domain",
    "url": "str — entry URL",
    "strategy": "str — primary approach name (e.g. 'socrata_api', 'browser_form')",
    "fallback_strategies": ["str — ordered fallbacks if primary fails"],
    "tools": [{"name": "arsenal tool name", "reason": "why"}],
    "selectors": {"table": "css", "next_page": "css", "row": "css"},
    "api_endpoints": [{"url": "str", "method": "GET|POST", "params": {}}],
    "pagination": {"type": "offset|page|cursor|infinite_scroll|none",
                   "param": "str", "page_size": 1000},
    "anti_bot_plan": {"primary": "tool", "fallback": "tool", "captcha_solver": "tool|null"},
    "data_fields": ["field names to extract"],
    "output": {"format": "csv|json|xlsx", "filename_pattern": "{domain}_{date}.{ext}"},
    "schedule": {"cron": "0 2 * * *", "frequency": "daily|hourly|weekly"},
    "requirements": ["pip packages beyond the tool defaults"],
    "notes": "str — anything the AI wants the generator/executor to know",
}


def planning_context(
    store: MemoryStore,
    domain: str,
    url: str = "",
    wish_list: Optional[list[str]] = None,
    intel: Optional[dict] = None,
) -> dict:
    """
    Build the full planning bundle for `domain`.

    Merges any freshly-supplied `intel` into memory first (non-destructively),
    then returns:
      - what we already know (site memory)
      - the deterministic attack plan (recommended strategy order + warnings)
      - a concrete recommended tool stack for the detected protection profile
      - proven playbooks from similar sites (with scored reasoning)
      - platform-level patterns
      - the blueprint schema to fill in
    """
    site = store.get_or_create_site(domain)

    # Fold in fresh intel if provided (e.g. from recon or the extension)
    if intel:
        _merge_intel(site, intel)

    attack_plan = store.suggest_attack_plan(domain)
    similar = store.similar_sites_scored(domain, limit=5)
    platform_pattern = store.get_platform_advice(site.platform)

    stack = arsenal.recommend_stack(
        has_api=bool(site.api_endpoints),
        anti_bot=site.anti_bot,
        captcha=site.captcha_type,
        needs_js=site.platform in ("react", "angular", "aspnet"),
        has_pdfs=site.has_pdfs,
    )

    return {
        "domain": domain,
        "url": url or site.url_pattern,
        "wish_list": wish_list or [],
        "known_info": asdict(site),
        "attack_plan": attack_plan,
        "recommended_tool_stack": stack,
        "similar_sites": similar,
        "platform_pattern": asdict(platform_pattern) if platform_pattern else None,
        "blueprint_schema": BLUEPRINT_SCHEMA,
        "guidance": _guidance(site),
    }


def _guidance(site) -> list[str]:
    """Deterministic, situation-specific advice for the driving AI."""
    tips = [
        "Prefer API over HTML: 10-100x faster and far more stable.",
        "Order tools fastest-first, escalate to stealth only on failure.",
        "The generated scraper must paginate, retry with backoff, checkpoint, "
        "and normalize to CSV — the generator handles the scaffold; you supply "
        "selectors/endpoints/pagination in the blueprint.",
    ]
    if site.api_endpoints:
        tips.append(f"{len(site.api_endpoints)} API endpoint(s) already known — "
                    "lead with an HTTP strategy hitting them directly.")
    if site.anti_bot != "none":
        tips.append(f"Anti-bot '{site.anti_bot}' present — include a browser fallback "
                    "even if an API works today.")
    if site.captcha_type != "none":
        tips.append(f"CAPTCHA '{site.captcha_type}' — plan a solver only if it truly "
                    "gates the data; often the API path avoids it.")
    if site.change_log:
        tips.append(f"This site changed before ({len(site.change_log)} logged) — "
                    "build resilient selectors, avoid brittle nth-child chains.")
    if getattr(site, "api_schemas", None):
        n = len(site.api_schemas)
        tips.append(f"DEEP CAPTURE: {n} real API response schema(s) observed — use these "
                    "EXACT endpoints, fields, and container keys in the blueprint. No guessing "
                    "needed; the response shape is known.")
    if getattr(site, "request_templates", None):
        tips.append(f"{len(site.request_templates)} captured request payload(s) (POST/GraphQL) "
                    "available — replay their body structure for the scraper's requests.")
    if getattr(site, "ws_message_samples", None):
        tips.append("Realtime WebSocket frames were captured — if the data streams over WS, the "
                    "scraper should open the socket and parse frames rather than poll HTTP.")
    if site.platform == "socrata":
        tips.append("Socrata: use the /resource/{id}.json endpoint with $limit/$offset "
                    "and $where — no browser needed.")
    if site.platform == "arcgis":
        tips.append("ArcGIS: hit /FeatureServer/{n}/query?where=1=1&outFields=*&f=json "
                    "with resultOffset paging.")
    return tips


def _merge_intel(site, intel: dict):
    """Non-destructively fold fresh recon/extension intel into site memory."""
    for ep in intel.get("api_endpoints", []):
        url = ep.get("url") if isinstance(ep, dict) else ep
        if url and url not in site.api_endpoints:
            site.api_endpoints.append(url)
    for field in intel.get("data_fields", []):
        if field and field not in site.data_fields:
            site.data_fields.append(field)
    if intel.get("platform") and site.platform == "unknown":
        site.platform = intel["platform"]
    if intel.get("anti_bot") and intel["anti_bot"] != "none":
        site.anti_bot = intel["anti_bot"]
    if intel.get("captcha_type") and intel["captcha_type"] != "none":
        site.captcha_type = intel["captcha_type"]
    if intel.get("pagination_type"):
        site.pagination_type = intel["pagination_type"]
    if intel.get("has_downloads"):
        site.has_downloads = True
    if intel.get("has_pdfs"):
        site.has_pdfs = True
