"""
Persistent memory store.
========================
Two tiers of accumulated knowledge, plus a session log:

1. SITE KNOWLEDGE (per-domain) — what worked (strategy, selectors, APIs,
   pagination), what failed, protection profile (anti-bot / CAPTCHA / rate
   limits), platform, data shape, and change history.

2. PLATFORM PATTERNS (cross-site) — generalizations that let an unseen site
   inherit what worked on similar ones: per-platform strategy rankings, common
   selectors, and handling notes.

3. SESSION LOG — a rolling record of scrape sessions.

Persisted as JSON; loading is tolerant of schema drift across versions.
Deterministic. No LLM.
"""

from __future__ import annotations

from pathlib import Path
from datetime import datetime, timezone
from typing import Any, Optional
from dataclasses import dataclass, field, asdict

import orjson


@dataclass
class SiteMemory:
    """Everything we know about a specific domain."""
    domain: str
    url_pattern: str = ""
    platform: str = "unknown"  # socrata, arcgis, aspnet, react, custom
    platform_confidence: float = 0.0

    # What works
    best_strategy: str = ""
    fallback_strategies: list[str] = field(default_factory=list)
    known_selectors: dict[str, str] = field(default_factory=dict)
    api_endpoints: list[str] = field(default_factory=list)
    pagination_type: str = "unknown"  # api_offset, page_number, cursor, infinite_scroll, none
    pagination_config: dict = field(default_factory=dict)

    # Protection
    anti_bot: str = "none"  # cloudflare, datadome, captcha, rate_limit, none
    captcha_type: str = "none"  # turnstile, recaptcha_v2, recaptcha_v3, hcaptcha, none
    rate_limit: dict = field(default_factory=dict)  # {requests_per_sec, burst_limit, cooldown}
    requires_auth: bool = False
    auth_flow: dict = field(default_factory=dict)

    # Data shape
    data_fields: list[str] = field(default_factory=list)
    has_pdfs: bool = False
    has_downloads: bool = False
    download_urls: list[str] = field(default_factory=list)

    # Realtime / rich intel (from the Chrome extension Scout)
    websocket_urls: list[str] = field(default_factory=list)
    has_websockets: bool = False

    # Deep capture (CDP debugger) — real observed request/response shapes
    api_schemas: dict = field(default_factory=dict)        # endpoint_url -> {fields, container, sample}
    ws_message_samples: list = field(default_factory=list) # [{direction, payload, fields}]
    request_templates: list = field(default_factory=list)  # [{url, method, contentType, body}] (POST/GraphQL)

    # Selectorless extraction — a learned, redesign-resilient extraction rule
    extraction_rule: dict = field(default_factory=dict)    # {mode, record_sig, field_paths, labels}

    # Stats
    total_attempts: int = 0
    successes: int = 0
    failures: int = 0
    success_rate: float = 0.0
    strategy_stats: dict[str, dict] = field(default_factory=dict)  # {strategy: {success, fail}}
    selector_stats: dict[str, dict] = field(default_factory=dict)

    # History
    first_seen: str = ""
    last_success: str = ""
    last_failure: str = ""
    last_attempt: str = ""
    change_log: list[dict] = field(default_factory=list)  # [{date, what_changed, old, new}]

    # Generated scraper
    has_scraper: bool = False
    scraper_path: str = ""
    scraper_version: int = 0

    def record_attempt(self, strategy: str, success: bool, details: dict = None):
        """Record a scrape attempt and update stats."""
        now = datetime.now(timezone.utc).isoformat()
        self.total_attempts += 1
        self.last_attempt = now

        if success:
            self.successes += 1
            self.last_success = now
            self.best_strategy = strategy
        else:
            self.failures += 1
            self.last_failure = now

        if strategy not in self.strategy_stats:
            self.strategy_stats[strategy] = {"success": 0, "fail": 0}
        self.strategy_stats[strategy]["success" if success else "fail"] += 1

        self.success_rate = self.successes / max(self.total_attempts, 1)

    def record_change(self, what: str, old_value: Any, new_value: Any):
        """Record when something about the site changes."""
        self.change_log.append({
            "date": datetime.now(timezone.utc).isoformat(),
            "what": what,
            "old": str(old_value),
            "new": str(new_value),
        })


@dataclass
class PlatformPattern:
    """Cross-site patterns for a platform type."""
    platform: str
    total_sites: int = 0
    total_attempts: int = 0
    total_successes: int = 0

    # Strategy rankings: {strategy: success_rate}
    strategy_rankings: dict[str, float] = field(default_factory=dict)

    # Common selectors seen across sites of this platform
    common_selectors: dict[str, list] = field(default_factory=dict)

    # Common special handling needed
    common_handling: list[str] = field(default_factory=list)

    # Pagination patterns
    pagination_patterns: dict[str, int] = field(default_factory=dict)  # {type: count}

    def suggest_strategy(self) -> list[str]:
        """Return strategies sorted by success rate for this platform."""
        return sorted(
            self.strategy_rankings.keys(),
            key=lambda s: self.strategy_rankings[s],
            reverse=True,
        )


class MemoryStore:
    """Persistent site/platform knowledge, backed by JSON files on disk."""

    def __init__(self, knowledge_dir: Path):
        self.knowledge_dir = Path(knowledge_dir)
        self.knowledge_dir.mkdir(parents=True, exist_ok=True)

        self.sites: dict[str, SiteMemory] = {}
        self.platforms: dict[str, PlatformPattern] = {}
        self.scrape_sessions: list[dict] = []

        # Files
        self._sites_file = self.knowledge_dir / "sites.json"
        self._platforms_file = self.knowledge_dir / "platforms.json"
        self._sessions_file = self.knowledge_dir / "sessions.json"
        self._v1_knowledge = None  # Will hold imported v1 data

    async def load(self):
        """Load memory from disk (tolerant of schema drift across versions)."""
        self.load_sync()

    async def save(self):
        """Persist memory to disk."""
        self._sites_file.write_bytes(orjson.dumps(
            {domain: asdict(site) for domain, site in self.sites.items()},
            option=orjson.OPT_INDENT_2,
        ))
        self._platforms_file.write_bytes(orjson.dumps(
            {p: asdict(pattern) for p, pattern in self.platforms.items()},
            option=orjson.OPT_INDENT_2,
        ))
        self._sessions_file.write_bytes(orjson.dumps(
            self.scrape_sessions[-1000:],  # Keep last 1000 sessions
            option=orjson.OPT_INDENT_2,
        ))
        print(f"[memory] Saved {len(self.sites)} sites, {len(self.platforms)} platforms, "
              f"{len(self.scrape_sessions)} sessions")

    # -----------------------------------------------------------------------
    # Query API — used by LLM Brain
    # -----------------------------------------------------------------------

    def get_site(self, domain: str) -> Optional[SiteMemory]:
        """Get everything we know about a domain."""
        return self.sites.get(domain)

    def get_or_create_site(self, domain: str) -> SiteMemory:
        """Get or create a site memory entry."""
        if domain not in self.sites:
            self.sites[domain] = SiteMemory(
                domain=domain,
                first_seen=datetime.now(timezone.utc).isoformat(),
            )
        return self.sites[domain]

    def get_platform_advice(self, platform: str) -> Optional[PlatformPattern]:
        """Get cross-site patterns for a platform type."""
        return self.platforms.get(platform)

    def find_similar_sites(self, domain: str, limit: int = 5) -> list[SiteMemory]:
        """Find sites with similar characteristics (same platform, same anti-bot)."""
        target = self.sites.get(domain)
        if not target:
            return []

        scored = []
        for d, site in self.sites.items():
            if d == domain:
                continue
            score = 0
            if site.platform == target.platform:
                score += 3
            if site.anti_bot == target.anti_bot:
                score += 2
            if site.captcha_type == target.captcha_type:
                score += 2
            if site.pagination_type == target.pagination_type:
                score += 1
            if site.success_rate > 0.8:
                score += 1  # Prefer sites we've cracked
            if score > 0:
                scored.append((score, site))

        scored.sort(key=lambda x: x[0], reverse=True)
        return [s for _, s in scored[:limit]]

    @staticmethod
    def _jaccard(a: set, b: set) -> float:
        if not a or not b:
            return 0.0
        return len(a & b) / len(a | b)

    def similar_sites_scored(self, domain: str, limit: int = 5) -> list[dict]:
        """
        Enhanced, fully deterministic similarity (no LLM / no embeddings).

        Combines categorical match (platform, anti-bot, captcha, pagination)
        with fuzzy signal overlap:
          - Jaccard over data_fields (do they collect the same kind of data?)
          - Jaccard over api endpoint host+path tokens (same platform shape?)

        Returns dicts with a transparent score breakdown so the driving AI
        can see WHY two sites are considered alike.
        """
        target = self.sites.get(domain)
        if not target:
            return []

        def field_tokens(s: SiteMemory) -> set:
            return {f.strip().lower() for f in s.data_fields if f and f.strip()}

        def api_tokens(s: SiteMemory) -> set:
            toks: set = set()
            for ep in s.api_endpoints:
                for part in ep.replace("https://", "").replace("http://", "").split("/"):
                    if part and not part.startswith("?"):
                        toks.add(part.lower()[:40])
            return toks

        t_fields, t_apis = field_tokens(target), api_tokens(target)
        results = []
        for d, site in self.sites.items():
            if d == domain:
                continue
            breakdown = {}
            score = 0.0
            if site.platform == target.platform and site.platform != "unknown":
                breakdown["platform"] = 3.0
                score += 3.0
            if site.anti_bot == target.anti_bot and site.anti_bot != "none":
                breakdown["anti_bot"] = 2.0
                score += 2.0
            if site.captcha_type == target.captcha_type and site.captcha_type != "none":
                breakdown["captcha"] = 2.0
                score += 2.0
            if site.pagination_type == target.pagination_type and site.pagination_type != "unknown":
                breakdown["pagination"] = 1.0
                score += 1.0
            fj = self._jaccard(t_fields, field_tokens(site))
            if fj > 0:
                breakdown["field_overlap"] = round(fj * 3.0, 2)
                score += fj * 3.0
            aj = self._jaccard(t_apis, api_tokens(site))
            if aj > 0:
                breakdown["api_overlap"] = round(aj * 2.0, 2)
                score += aj * 2.0
            if site.success_rate > 0.8:
                breakdown["proven"] = 1.0
                score += 1.0
            if score > 0:
                results.append({
                    "domain": site.domain,
                    "platform": site.platform,
                    "best_strategy": site.best_strategy,
                    "success_rate": round(site.success_rate, 3),
                    "anti_bot": site.anti_bot,
                    "api_endpoints": site.api_endpoints[:3],
                    "known_selectors": site.known_selectors,
                    "score": round(score, 2),
                    "why": breakdown,
                })
        results.sort(key=lambda x: x["score"], reverse=True)
        return results[:limit]

    # Strategies that only make sense when the site actually needs them
    _NICHE_STRATEGIES = {"sftp", "pdf", "ocr", "captcha_solver"}
    # API-first strategies (prefer these when API endpoints are known)
    _API_STRATEGIES = {"requests", "httpx", "aiohttp", "curl_cffi", "sodapy", "arcgis"}
    # Browser strategies (need these for JS-rendered pages)
    _BROWSER_STRATEGIES = {"playwright", "patchright", "nodriver", "drission", "selenium", "camoufox"}

    def suggest_attack_plan(self, domain: str) -> dict:
        """
        Build an attack plan for a domain based on everything we know.
        This is the core intelligence the LLM Brain uses.
        """
        site = self.get_or_create_site(domain)
        platform_advice = self.get_platform_advice(site.platform)
        similar = self.find_similar_sites(domain)

        plan = {
            "domain": domain,
            "known_info": asdict(site),
            "platform_advice": asdict(platform_advice) if platform_advice else None,
            "similar_sites": [
                {
                    "domain": s.domain,
                    "strategy": s.best_strategy,
                    "success_rate": s.success_rate,
                    "platform": s.platform,
                }
                for s in similar
            ],
            "recommended_strategies": [],
            "warnings": [],
        }

        # --- Build smart strategy recommendation ---
        candidates = []

        # 1. If we already know what works for this exact domain, lead with that
        if site.best_strategy and site.success_rate > 0.7:
            candidates.append(site.best_strategy)

        # 2. If we have fallback strategies from v1 learning, add them
        if site.fallback_strategies:
            candidates.extend(site.fallback_strategies)

        # 3. Platform-level strategies
        if platform_advice:
            candidates.extend(platform_advice.suggest_strategy())

        # 4. What worked for similar sites
        for s in similar[:3]:
            if s.best_strategy and s.success_rate > 0.5:
                candidates.append(s.best_strategy)

        # --- Filter out irrelevant strategies ---
        has_apis = bool(site.api_endpoints)
        has_pdfs = site.has_pdfs
        needs_browser = site.anti_bot != "none" or site.platform in ("aspnet", "angular")

        filtered = []
        for s in candidates:
            # Skip niche tools unless the site actually needs them
            if s in self._NICHE_STRATEGIES:
                if s == "pdf" and not has_pdfs:
                    continue
                if s == "sftp":
                    continue  # SFTP is never auto-recommended
                if s == "ocr" and not has_pdfs:
                    continue

            # If we have API endpoints, prefer API strategies first
            if has_apis and s in self._BROWSER_STRATEGIES:
                # Still include browser strategies but don't prioritize them
                # They'll be added at the end as fallbacks
                continue

            filtered.append(s)

        # If APIs detected, ensure at least one API strategy is first
        if has_apis and not any(s in self._API_STRATEGIES for s in filtered):
            if site.platform == "socrata":
                filtered.insert(0, "requests")
            elif site.platform == "arcgis":
                filtered.insert(0, "requests")
            else:
                filtered.insert(0, "httpx")

        # If anti-bot detected, ensure browser strategies are included
        if needs_browser:
            browser_in = [s for s in filtered if s in self._BROWSER_STRATEGIES]
            if not browser_in:
                filtered.extend(["playwright", "patchright"])

        # Add browser fallbacks at the end for API sites (in case API changes)
        if has_apis:
            browser_fallbacks = [s for s in candidates if s in self._BROWSER_STRATEGIES]
            filtered.extend(browser_fallbacks)

        # --- Deduplicate while preserving order ---
        seen = set()
        unique = []
        for s in filtered:
            if s not in seen:
                seen.add(s)
                unique.append(s)
        plan["recommended_strategies"] = unique

        # --- Add warnings ---
        if site.anti_bot != "none":
            plan["warnings"].append(f"Anti-bot detected: {site.anti_bot}")
        if site.captcha_type != "none":
            plan["warnings"].append(f"CAPTCHA: {site.captcha_type}")
        if site.requires_auth:
            plan["warnings"].append("Authentication required")
        if site.change_log:
            last_change = site.change_log[-1]
            plan["warnings"].append(f"Site changed on {last_change['date']}: {last_change['what']}")
        if has_apis:
            plan["warnings"].append(f"API endpoints detected: {len(site.api_endpoints)}")

        return plan

    def stats(self) -> dict:
        """Return memory statistics."""
        return {
            "sites": len(self.sites),
            "platforms": len(self.platforms),
            "sessions": len(self.scrape_sessions),
            "total_attempts": sum(s.total_attempts for s in self.sites.values()),
            "total_successes": sum(s.successes for s in self.sites.values()),
            "platforms_known": sorted(self.platforms.keys()),
        }

    def load_sync(self):
        """
        Synchronous load — reads our own JSON files without the async v1 import.
        Used by the MCP server singleton. Safe to call repeatedly.
        """
        if self._sites_file.exists():
            data = orjson.loads(self._sites_file.read_bytes())
            self.sites = {}
            for domain, site_data in data.items():
                # tolerate schema additions/removals across versions
                valid = {k: v for k, v in site_data.items()
                         if k in SiteMemory.__dataclass_fields__}
                self.sites[domain] = SiteMemory(**valid)
        if self._platforms_file.exists():
            data = orjson.loads(self._platforms_file.read_bytes())
            self.platforms = {}
            for platform, pattern_data in data.items():
                valid = {k: v for k, v in pattern_data.items()
                         if k in PlatformPattern.__dataclass_fields__}
                self.platforms[platform] = PlatformPattern(**valid)
        if self._sessions_file.exists():
            self.scrape_sessions = orjson.loads(self._sessions_file.read_bytes())
        return self

    def save_sync(self):
        """Synchronous persist (mirror of async save)."""
        self._sites_file.write_bytes(orjson.dumps(
            {domain: asdict(site) for domain, site in self.sites.items()},
            option=orjson.OPT_INDENT_2,
        ))
        self._platforms_file.write_bytes(orjson.dumps(
            {p: asdict(pattern) for p, pattern in self.platforms.items()},
            option=orjson.OPT_INDENT_2,
        ))
        self._sessions_file.write_bytes(orjson.dumps(
            self.scrape_sessions[-1000:], option=orjson.OPT_INDENT_2,
        ))

    def search_sites(self, query: str = "", platform: str = "",
                     anti_bot: str = "", min_success: float = 0.0,
                     has_scraper: Optional[bool] = None, limit: int = 25) -> list[dict]:
        """
        Search/filter the knowledge base. All filters optional.
        `query` matches domain substring. Returns compact dicts.
        """
        q = query.strip().lower()
        out = []
        for site in self.sites.values():
            if q and q not in site.domain.lower():
                continue
            if platform and site.platform != platform:
                continue
            if anti_bot and site.anti_bot != anti_bot:
                continue
            if site.success_rate < min_success:
                continue
            if has_scraper is not None and site.has_scraper != has_scraper:
                continue
            out.append({
                "domain": site.domain,
                "platform": site.platform,
                "anti_bot": site.anti_bot,
                "best_strategy": site.best_strategy,
                "success_rate": round(site.success_rate, 3),
                "total_attempts": site.total_attempts,
                "has_scraper": site.has_scraper,
                "n_fields": len(site.data_fields),
                "n_apis": len(site.api_endpoints),
            })
        out.sort(key=lambda x: (x["success_rate"], x["total_attempts"]), reverse=True)
        return out[:limit]
