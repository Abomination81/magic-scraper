"""
Learning write-back — record what worked, weight the next plan by it.
====================================================================
Not ML. A feedback loop over the JSON site memory: after a scrape succeeds we
store which strategy, fetch tier, and pagination/id shape worked, and roll it up
to a per-platform ranking so a win on one Socrata portal nudges the planner
toward the same approach on a similar portal it hasn't seen.

  • record_win(...)     — persist the winning strategy + fetcher + pagination/id
    shape for a domain, and update the platform-level ranking.
  • prior_guidance(...)  — before planning, recall what worked for this domain, on
    the same platform, and on domains with a similar feature profile (TF-IDF), as
    per-strategy weight boosts the planner adds to its cold-start ranking.

Reuses MemoryStore (SiteMemory/PlatformPattern) + the semantic index; this module
is the glue. Deterministic. No LLM.
"""

from __future__ import annotations

from abom81.memory import MemoryStore, PlatformPattern
from abom81 import semantic


def record_win(store: MemoryStore, domain: str, strategy: str, *,
               platform: str = "", fetch_engine: str = "",
               pagination_type: str = "", pagination_config: dict = None,
               id_format: str = "", records: int = 0,
               api_endpoints: list = None) -> dict:
    """
    Persist a successful scrape's winning recipe for `domain` and generalize it to
    the platform. Records the strategy as a success, remembers the fetch tier and
    pagination/id shape, and nudges the platform-level strategy ranking so similar
    unseen sites inherit the preference.
    """
    domain = domain.strip().lower()
    site = store.get_or_create_site(domain)
    site.record_attempt(strategy, True, {"count": records})
    if platform and site.platform in ("", "unknown"):
        site.platform = platform
    if fetch_engine:
        site.pagination_config = {**(site.pagination_config or {}), "fetch_engine": fetch_engine}
    if pagination_type:
        site.pagination_type = pagination_type
    if pagination_config:
        site.pagination_config = {**(site.pagination_config or {}), **pagination_config}
    if id_format:
        site.pagination_config = {**(site.pagination_config or {}), "id_format": id_format}
    if api_endpoints:
        for e in api_endpoints:
            if e and e not in site.api_endpoints:
                site.api_endpoints.append(e)

    # Roll up the platform ranking so this strategy is favored on similar sites.
    plat = platform or site.platform
    if plat and plat != "unknown":
        pp = store.platforms.get(plat)
        if pp is None:
            pp = PlatformPattern(platform=plat)
            store.platforms[plat] = pp
        old = pp.strategy_rankings.get(strategy, 0.7)
        pp.strategy_rankings[strategy] = min(1.0, old * 0.85 + 0.15)
        pp.total_successes += 1
        pp.total_attempts += 1
        if pagination_type:
            pp.pagination_patterns[pagination_type] = pp.pagination_patterns.get(pagination_type, 0) + 1

    store.save_sync()
    return {"recorded": True, "domain": domain, "strategy": strategy,
            "platform": plat, "success_rate": round(site.success_rate, 3),
            "generalized_to_platform": bool(plat and plat != "unknown")}


def prior_guidance(store: MemoryStore, domain: str, platform: str = "",
                   limit_similar: int = 5) -> dict:
    """
    Recall prior evidence for `domain` as per-strategy leverage boosts:

      • this domain's own best_strategy / strategy_stats   (strongest signal)
      • the platform's ranked strategies                    (medium)
      • strategies that won on semantically-similar domains (generalization)

    Returns {boosts: {strategy: float}, evidence: [...]} — the planner adds each
    boost to that strategy's cold-start leverage, so learning compounds.
    """
    domain = domain.strip().lower()
    boosts: dict[str, float] = {}
    evidence: list[dict] = []

    def bump(strat: str, amt: float, why: str, src: str):
        if not strat:
            return
        boosts[strat] = boosts.get(strat, 0.0) + amt
        evidence.append({"strategy": strat, "boost": amt, "source": src, "why": why})

    # 1. This exact domain — the strongest evidence.
    site = store.get_site(domain)
    plat = platform or (site.platform if site else "")
    if site:
        if site.best_strategy:
            bump(site.best_strategy, 3.0 * min(1.0, site.success_rate + 0.3),
                 f"won here before (success_rate={round(site.success_rate,2)})", "self")
        for s, st in (site.strategy_stats or {}).items():
            wins = st.get("success", 0)
            if wins and s != site.best_strategy:
                bump(s, min(1.5, 0.5 * wins), f"{wins} prior win(s) here", "self")

    # 2. Platform-level ranking — medium generalization.
    if plat and plat != "unknown":
        pp = store.platforms.get(plat)
        if pp is not None:
            for s in pp.suggest_strategy()[:3]:
                r = pp.strategy_rankings.get(s, 0.0)
                if r > 0:
                    bump(s, 1.2 * r, f"ranks well on {plat} platform (r={round(r,2)})", "platform")

    # 3. Semantically-similar domains — the generalization leap.
    try:
        for sim in semantic.hybrid_similar(store, domain, limit=limit_similar):
            sd = store.get_site(sim.get("domain", ""))
            if sd and sd.best_strategy and sd.success_rate > 0.3:
                score = float(sim.get("score", sim.get("similarity", 0.0)) or 0.0)
                bump(sd.best_strategy, min(1.2, 1.5 * score * sd.success_rate),
                     f"worked on similar site {sd.domain} (sim={round(score,2)})", "similar")
    except Exception:
        pass

    # Deduplicate evidence to the top contributors per strategy.
    evidence.sort(key=lambda e: e["boost"], reverse=True)
    return {"domain": domain, "platform": plat,
            "boosts": {k: round(v, 2) for k, v in boosts.items()},
            "evidence": evidence[:10],
            "has_prior": bool(boosts)}
