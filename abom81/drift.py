"""
Drift — detect when a site changed, and guide self-healing.
===========================================================
"Run forever" scrapers break when a site changes its DOM, moves an API, or adds
anti-bot. This module diffs fresh recon/intel against what memory recorded and
reports exactly what moved — feeding memory's `change_log` and handing the
driving AI a precise repair brief.

No LLM. Pure structural diffing.
"""

from __future__ import annotations


from abom81.memory import MemoryStore


def detect_drift(store: MemoryStore, domain: str, fresh_intel: dict,
                 record: bool = True) -> dict:
    """
    Compare `fresh_intel` (from recon or the extension) against stored memory.

    Returns a structured drift report:
        {
          domain, drifted: bool, severity: none|low|medium|high,
          changes: [{what, old, new, impact}],
          repair_brief: [str],           # concrete next actions for the AI
        }
    """
    site = store.get_site(domain)
    if not site:
        return {
            "domain": domain, "drifted": False, "severity": "none",
            "changes": [], "repair_brief": ["No prior memory — nothing to compare. This is a first observation."],
            "first_observation": True,
        }

    changes: list[dict] = []

    # --- Reachability / new blocking ---
    if fresh_intel.get("reachable") is False:
        changes.append({"what": "reachability", "old": "reachable", "new": "unreachable",
                        "impact": "high"})
    fresh_antibot = fresh_intel.get("anti_bot", "none")
    if fresh_antibot not in ("none", "unknown") and fresh_antibot != site.anti_bot:
        changes.append({"what": "anti_bot", "old": site.anti_bot, "new": fresh_antibot,
                        "impact": "high"})
    fresh_captcha = fresh_intel.get("captcha_type", "none")
    if fresh_captcha not in ("none", "") and fresh_captcha != site.captcha_type:
        changes.append({"what": "captcha", "old": site.captcha_type, "new": fresh_captcha,
                        "impact": "high"})

    # --- API endpoints moved / disappeared ---
    fresh_apis = {(e.get("url") if isinstance(e, dict) else e) for e in fresh_intel.get("api_endpoints", [])}
    fresh_apis = {u for u in fresh_apis if u}
    known_apis = set(site.api_endpoints)
    if known_apis:
        still_present = known_apis & fresh_apis
        if fresh_apis and not still_present:
            changes.append({"what": "api_endpoints", "old": sorted(known_apis)[:3],
                            "new": sorted(fresh_apis)[:3],
                            "impact": "high"})
        elif known_apis - fresh_apis and fresh_apis:
            changes.append({"what": "api_endpoints_partial",
                            "old": sorted(known_apis - fresh_apis)[:3],
                            "new": sorted(fresh_apis - known_apis)[:3],
                            "impact": "medium"})

    # --- Data fields changed (schema drift) ---
    fresh_fields = {f.strip().lower() for f in fresh_intel.get("data_fields", []) if f}
    known_fields = {f.strip().lower() for f in site.data_fields if f}
    if known_fields and fresh_fields:
        removed = known_fields - fresh_fields
        added = fresh_fields - known_fields
        overlap = len(known_fields & fresh_fields) / max(len(known_fields), 1)
        if overlap < 0.5:
            changes.append({"what": "schema", "old": sorted(removed)[:8],
                            "new": sorted(added)[:8],
                            "impact": "high"})
        elif removed or added:
            changes.append({"what": "schema_minor",
                            "old": sorted(removed)[:8], "new": sorted(added)[:8],
                            "impact": "low"})

    # --- Platform change (rebuild/reframework) ---
    fresh_platform = fresh_intel.get("platform", "unknown")
    if fresh_platform != "unknown" and site.platform != "unknown" and fresh_platform != site.platform:
        changes.append({"what": "platform", "old": site.platform, "new": fresh_platform,
                        "impact": "high"})

    # --- Severity ---
    impacts = [c["impact"] for c in changes]
    if "high" in impacts:
        severity = "high"
    elif "medium" in impacts:
        severity = "medium"
    elif impacts:
        severity = "low"
    else:
        severity = "none"

    report = {
        "domain": domain,
        "drifted": bool(changes),
        "severity": severity,
        "changes": changes,
        "repair_brief": _repair_brief(changes, site),
    }

    # Log to memory so history accumulates
    if record and changes:
        for c in changes:
            site.record_change(c["what"], c["old"], c["new"])
        store.save_sync()
        report["logged_to_memory"] = True

    return report


def _repair_brief(changes: list[dict], site) -> list[str]:
    """Turn a diff into concrete, ordered repair actions for the driving AI."""
    if not changes:
        return ["No drift detected — the existing scraper/selectors should still work."]
    brief = []
    kinds = {c["what"] for c in changes}
    if "reachability" in kinds:
        brief.append("Site is unreachable — check for a new anti-bot wall or a moved URL "
                     "before touching selectors.")
    if kinds & {"anti_bot", "captcha"}:
        brief.append("New protection appeared — escalate the tool stack (add a stealth "
                     "browser / solver) via `recommend_stack`, then regenerate.")
    if "api_endpoints" in kinds:
        brief.append("The known API endpoint(s) are gone. Re-scout to find the replacement "
                     "endpoint, update the blueprint's api_endpoints, and regenerate.")
    if "api_endpoints_partial" in kinds:
        brief.append("Some API endpoints changed — verify each still returns data; swap the "
                     "dead ones for the newly-discovered URLs.")
    if "schema" in kinds:
        brief.append("Major schema change — the output columns will be wrong. Re-map "
                     "data_fields to the new field names and regenerate.")
    if "schema_minor" in kinds:
        brief.append("Minor field changes — update data_fields but the scraper likely still "
                     "runs; verify with `run_scraper --test`.")
    if "platform" in kinds:
        brief.append("The site was rebuilt on a new platform — start fresh: re-scout, "
                     "re-plan, regenerate. Old selectors are void.")
    brief.append("After any change, validate with `run_scraper(test=True)` and `record_outcome`.")
    return brief
