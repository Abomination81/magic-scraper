"""
Self-heal — run a scraper, and on failure escalate the fetch engine and retry.
==============================================================================
The original design "generated a scraper and hoped." This closes that gap the
rest of the way: given a blueprint (or an existing generated scraper), run it;
if it comes back empty or errored, walk the arsenal's ESCALATION LADDER —
fastest engine first, stealthiest last — until one actually returns rows, then
record which engine won so future planning leads with it.

Because the generated scraper accepts `--engine`, escalation costs nothing but a
re-run: no regeneration per rung. Deterministic. No LLM.
"""

from __future__ import annotations

from typing import Optional

from abom81.memory import MemoryStore
from abom81 import arsenal, generator, executor

# Engines the generated-scraper template can actually drive itself.
# (Browser-only tools like zendriver/camoufox are reachable via 'scrapling',
#  which wraps them; byparr/residential_proxy are services/config, not engines.)
SUPPORTED_ENGINES = {"httpx", "curl_cffi", "rnet", "scrapling"}
_ALIAS = {"aiohttp": "httpx", "playwright": "scrapling", "patchright": "scrapling",
          "camoufox": "scrapling", "zendriver": "scrapling", "nodriver": "scrapling"}


def escalation_ladder(anti_bot: str = "none", captcha: str = "none",
                      needs_js: bool = False, has_api: bool = False) -> list[str]:
    """The ordered list of executable engines to try for this protection profile."""
    stack = arsenal.recommend_stack(has_api=has_api, anti_bot=anti_bot,
                                    captcha=captcha, needs_js=needs_js)["recommended_stack"]
    ladder: list[str] = []
    for tool in stack:
        eng = _ALIAS.get(tool, tool)
        if eng in SUPPORTED_ENGINES and eng not in ladder:
            ladder.append(eng)
    # Always ensure a sane baseline + the strongest engine are present
    for fallback in ("httpx", "curl_cffi", "scrapling"):
        if fallback not in ladder:
            ladder.append(fallback)
    return ladder


def run_with_healing(
    store: MemoryStore,
    blueprint: Optional[dict] = None,
    scraper: str = "",
    domain: str = "",
    test: bool = True,
    limit: int = 0,
    pacing: str = "",
    max_attempts: int = 4,
) -> dict:
    """
    Run a scraper with automatic engine escalation on failure.

    Provide EITHER `blueprint` (it will be generated first) OR `scraper`
    (name/path of an already-generated scraper). Returns a full trace of what
    was tried and what finally worked.
    """
    # 1. Ensure we have a runnable scraper
    if blueprint:
        domain = domain or blueprint.get("domain", "")
        gen = generator.generate(blueprint)
        scraper = gen["name"]
        anti_bot = (blueprint.get("known_info", {}) or {}).get("anti_bot", "") or \
                   (blueprint.get("anti_bot_plan", {}) or {}).get("detected", "none")
        has_api = bool(blueprint.get("api_endpoints"))
        captcha = (blueprint.get("anti_bot_plan", {}) or {}).get("captcha_solver") and "turnstile" or "none"
    else:
        if not scraper:
            return {"error": "provide either blueprint or scraper"}
        site = store.get_site(domain) if domain else None
        anti_bot = site.anti_bot if site else "none"
        captcha = site.captcha_type if site else "none"
        has_api = bool(site.api_endpoints) if site else True

    # 2. Build the escalation ladder for this profile
    ladder = escalation_ladder(anti_bot=anti_bot, captcha=captcha, has_api=has_api)[:max_attempts]

    # 3. Walk it until one engine yields rows
    attempts = []
    winner = None
    final = None
    tried_actual = set()
    for engine in ladder:
        res = executor.run_scraper(scraper, test=test, limit=limit, engine=engine)
        actual = res.get("engine", engine)  # the engine that really ran (may differ)
        attempts.append({
            "engine_requested": engine,
            "engine_actual": actual,
            "ok": res.get("ok"),
            "count": res.get("count", 0),
            "errors": res.get("errors", [])[:3],
        })
        final = res
        if res.get("ok"):
            winner = actual
            break
        # If the requested engine silently fell back to one we've already tried,
        # there's no point trying more rungs that resolve to the same engine.
        tried_actual.add(actual)

    # 4. Record the outcome (learn loop): success attributes to the winning engine
    if domain:
        site = store.get_or_create_site(domain)
        site.record_attempt(winner or (ladder[-1] if ladder else "unknown"),
                            bool(winner), {"count": final.get("count", 0) if final else 0})
        if winner:
            site.has_scraper = True
            site.scraper_path = final.get("scraper_path", "")
            site.best_strategy = winner
        store.save_sync()

    return {
        "healed": bool(winner),
        "winning_engine": winner,
        "ladder_tried": ladder,
        "attempts": attempts,
        "scraper": scraper,
        "result": final,
        "note": (f"Success with '{winner}' after {len(attempts)} attempt(s)." if winner
                 else f"All {len(attempts)} engines failed — a browser service (byparr) or "
                      "residential_proxy may be required, or the target needs manual review."),
    }
