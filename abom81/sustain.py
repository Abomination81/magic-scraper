"""
Sustain — scrape durably: rotate identity, respect the host, survive blocks.
===========================================================================
The difference between a one-shot scrape that gets IP-banned and a harvester that
runs for weeks. Universal (works on any site), no scope creep.

  • PolitenessGovernor — per-domain rate limiting, robots.txt respect, and
    ADAPTIVE backoff (slow down on 429/block, speed up on success). On by default.
  • IdentityPool — rotating (proxy, fingerprint) identities. Fingerprints come
    from browserforge (realistic UA + headers); proxies from config/env. On a
    detected block the current identity is retired and a fresh one is issued.

Both plug into smart_fetch so every fetch is polite and rotates automatically.
Deterministic. No LLM.
"""

from __future__ import annotations

import time
from urllib.parse import urlparse

from abom81.config import settings
from abom81.frontier import registered_domain


# ---------------------------------------------------------------------------
# Politeness governor
# ---------------------------------------------------------------------------
class PolitenessGovernor:
    """Per-domain rate limiting + robots.txt + adaptive backoff."""

    def __init__(self, default_delay: float = 1.0, respect_robots: bool = True,
                 max_delay: float = 30.0):
        self.default_delay = default_delay
        self.max_delay = max_delay
        self.respect_robots = respect_robots
        self._delay: dict[str, float] = {}     # current per-domain delay
        self._last: dict[str, float] = {}       # last request time per domain
        self._lat: dict[str, list] = {}         # recent per-domain latencies (creep detection)
        self._robots: dict[str, object] = {}    # cached robotparser per domain
        self._crawl_delay: dict[str, float] = {}

    def _robots_for(self, url: str):
        dom = urlparse(url).netloc
        if dom in self._robots:
            return self._robots[dom]
        rp = None
        if self.respect_robots:
            try:
                import urllib.robotparser
                import httpx
                rp = urllib.robotparser.RobotFileParser()
                base = f"{urlparse(url).scheme}://{dom}"
                txt = httpx.get(base + "/robots.txt", timeout=10,
                                headers={"User-Agent": settings.user_agent}).text
                rp.parse(txt.splitlines())
                cd = rp.crawl_delay(settings.user_agent)
                if cd:
                    self._crawl_delay[registered_domain(url)] = float(cd)
            except Exception:
                rp = None
        self._robots[dom] = rp
        return rp

    def allowed(self, url: str) -> bool:
        """robots.txt allow check (fail-open if robots can't be fetched)."""
        if not self.respect_robots:
            return True
        rp = self._robots_for(url)
        if rp is None:
            return True
        try:
            return rp.can_fetch(settings.user_agent, url)
        except Exception:
            return True

    def wait(self, url: str):
        """Block until it's polite to hit this domain (honors crawl-delay)."""
        dom = registered_domain(url)
        delay = max(self._delay.get(dom, self.default_delay),
                    self._crawl_delay.get(dom, 0.0))
        elapsed = time.monotonic() - self._last.get(dom, 0.0)
        if elapsed < delay:
            time.sleep(delay - elapsed)
        self._last[dom] = time.monotonic()

    def record(self, url: str, ok: bool, throttled: bool = False,
               retry_after: float = 0.0):
        """Adapt the delay: back off on block/throttle, gently recover on success.
        Honors a server Retry-After when given."""
        dom = registered_domain(url)
        cur = self._delay.get(dom, self.default_delay)
        if retry_after and retry_after > cur:
            self._delay[dom] = min(self.max_delay, float(retry_after))
        elif throttled or not ok:
            self._delay[dom] = min(self.max_delay, cur * 2)
        elif ok:
            self._delay[dom] = max(self.default_delay, cur * 0.9)

    def note_latency(self, url: str, elapsed: float):
        """
        Pre-emptive backoff: a rising response latency often precedes a hard block
        (the WAF is inspecting you). Track a per-domain baseline; if the recent
        response is markedly slower than baseline, slow down BEFORE getting banned.
        """
        dom = registered_domain(url)
        hist = self._lat.setdefault(dom, [])
        hist.append(elapsed)
        if len(hist) > 8:
            hist.pop(0)
        if len(hist) >= 4:
            baseline = sorted(hist)[len(hist) // 2]     # median of the window
            if baseline > 0 and elapsed > baseline * 2.5:
                cur = self._delay.get(dom, self.default_delay)
                self._delay[dom] = min(self.max_delay, cur * 1.5)
                return True
        return False

    def stats(self) -> dict:
        return {"domains": len(self._delay),
                "delays": {k: round(v, 2) for k, v in list(self._delay.items())[:20]}}


# ---------------------------------------------------------------------------
# Identity pool — rotating (proxy, fingerprint)
# ---------------------------------------------------------------------------
class Identity:
    __slots__ = ("proxy", "headers", "id", "burned")

    def __init__(self, proxy, headers, id):
        self.proxy = proxy
        self.headers = headers
        self.id = id
        self.burned = False


class IdentityPool:
    """
    Issues rotating (proxy, fingerprint) identities. Fingerprints via browserforge
    (realistic UA + header set); proxies from a list (config/env). On a block,
    `retire()` the identity and `get()` returns a fresh one.
    """

    def __init__(self, proxies: list[str] = None):
        self.proxies = proxies or self._load_proxies()
        self._pool: list[Identity] = []
        self._i = 0
        self._n = 0

    def _load_proxies(self) -> list[str]:
        from abom81.util import proxy_list
        return proxy_list()  # [None] = direct

    def _fingerprint(self) -> dict:
        """A realistic header set. Uses browserforge if available, else a default."""
        try:
            from browserforge.headers import HeaderGenerator
            return dict(HeaderGenerator().generate())
        except Exception:
            return {"User-Agent": settings.user_agent,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9"}

    def get(self) -> Identity:
        """Round-robin a live identity, minting new ones as needed."""
        live = [i for i in self._pool if not i.burned]
        if len(live) < max(1, len(self.proxies)):
            proxy = self.proxies[self._n % len(self.proxies)]
            self._n += 1
            ident = Identity(proxy, self._fingerprint(), self._n)
            self._pool.append(ident)
            return ident
        self._i = (self._i + 1) % len(live)
        return live[self._i]

    def retire(self, ident: Identity):
        """Burn an identity that got blocked so it's not reused."""
        ident.burned = True

    def stats(self) -> dict:
        return {"total": len(self._pool),
                "live": sum(1 for i in self._pool if not i.burned),
                "proxies": len([p for p in self.proxies if p])}


# Module-level singletons used by smart_fetch (opt-in via settings/env).
_GOVERNOR = PolitenessGovernor(
    default_delay=float(settings.pacing.get("min_delay", 1.0)),
    respect_robots=True,
)
_POOL = IdentityPool()


def governor() -> PolitenessGovernor:
    return _GOVERNOR


def identity_pool() -> IdentityPool:
    return _POOL


def sustain_stats() -> dict:
    return {"governor": _GOVERNOR.stats(), "identity_pool": _POOL.stats()}
