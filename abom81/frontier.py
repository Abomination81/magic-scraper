"""
Crawl frontier — scale to 100k+ sites without re-fetching or melting hosts.
==========================================================================
The primitives Common Crawl / large crawlers use, distilled to dependency-free
Python you can drop into any orchestration:

  • BloomFilter    — a probabilistic seen-set: 10B URLs in ~12GB vs ~1TB for a
                     hash set. O(1) "have I fetched this?" at massive scale.
  • shard_for      — consistent-hash a URL to a worker by registered domain, so
                     each worker owns whole hosts (politeness stays local, no
                     cross-worker rate-limit coordination).
  • DomainThrottle — per-domain backpressure: raise/lower concurrency per host on
                     success/failure signals, and bound total in-flight work.

Deterministic. No LLM. No external deps (pure stdlib).
"""

from __future__ import annotations

import hashlib
import math
import time
from urllib.parse import urlparse


# ---------------------------------------------------------------------------
# Bloom filter — probabilistic seen-set
# ---------------------------------------------------------------------------
class BloomFilter:
    """Space-efficient membership set with a tunable false-positive rate."""

    def __init__(self, capacity: int = 1_000_000, error_rate: float = 0.001):
        self.capacity = capacity
        self.error_rate = error_rate
        # optimal m (bits) and k (hashes)
        self.m = max(8, int(-(capacity * math.log(error_rate)) / (math.log(2) ** 2)))
        self.k = max(1, int((self.m / capacity) * math.log(2)))
        self.bits = bytearray((self.m + 7) // 8)
        self.n = 0

    def _hashes(self, item: str):
        data = item.encode("utf-8", "replace")
        h1 = int.from_bytes(hashlib.blake2b(data, digest_size=8).digest(), "big")
        h2 = int.from_bytes(hashlib.sha1(data).digest()[:8], "big")
        for i in range(self.k):
            yield (h1 + i * h2) % self.m

    def add(self, item: str) -> bool:
        """Add item; return True if it was (probably) already present."""
        present = True
        for bit in self._hashes(item):
            byte, off = bit >> 3, bit & 7
            if not (self.bits[byte] >> off) & 1:
                present = False
                self.bits[byte] |= (1 << off)
        if not present:
            self.n += 1
        return present

    def __contains__(self, item: str) -> bool:
        return all((self.bits[bit >> 3] >> (bit & 7)) & 1 for bit in self._hashes(item))

    def stats(self) -> dict:
        return {"capacity": self.capacity, "added": self.n, "bits": self.m,
                "hashes": self.k, "bytes": len(self.bits),
                "fill_ratio": round(sum(bin(b).count("1") for b in self.bits) / self.m, 4)}


# ---------------------------------------------------------------------------
# Consistent-hash sharding by registered domain
# ---------------------------------------------------------------------------
def registered_domain(url: str) -> str:
    """Best-effort registered domain (last two labels; handles common 2nd-levels)."""
    host = urlparse(url if "://" in url else "https://" + url).netloc.lower().split(":")[0]
    parts = host.split(".")
    if len(parts) <= 2:
        return host
    # crude public-suffix handling for the common gov/edu/co.uk-style cases
    second = {"co", "gov", "org", "ac", "com", "net", "edu"}
    if parts[-2] in second and len(parts) >= 3:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def shard_for(url: str, num_workers: int) -> int:
    """Assign a URL to a worker 0..num_workers-1 by its registered domain."""
    dom = registered_domain(url)
    h = int.from_bytes(hashlib.blake2b(dom.encode(), digest_size=4).digest(), "big")
    return h % max(1, num_workers)


# ---------------------------------------------------------------------------
# Per-domain adaptive throttle (backpressure)
# ---------------------------------------------------------------------------
class DomainThrottle:
    """
    Adaptive per-domain concurrency + politeness. On success, gently raise the
    allowed concurrency; on 429/5xx, back off. Enforces a min delay between
    requests to the same host and a global in-flight ceiling.
    """

    def __init__(self, global_max: int = 64, per_domain_start: int = 2,
                 per_domain_max: int = 8, min_delay: float = 0.2):
        self.global_max = global_max
        self.per_domain_max = per_domain_max
        self.min_delay = min_delay
        self._limit: dict[str, int] = {}
        self._inflight: dict[str, int] = {}
        self._last: dict[str, float] = {}
        self._global_inflight = 0
        self._start = per_domain_start

    def _dom(self, url):
        return registered_domain(url)

    def can_dispatch(self, url: str, now: float | None = None) -> bool:
        now = now if now is not None else time.monotonic()
        d = self._dom(url)
        limit = self._limit.get(d, self._start)
        if self._global_inflight >= self.global_max:
            return False
        if self._inflight.get(d, 0) >= limit:
            return False
        if now - self._last.get(d, 0) < self.min_delay:
            return False
        return True

    def dispatch(self, url: str, now: float | None = None):
        d = self._dom(url)
        self._inflight[d] = self._inflight.get(d, 0) + 1
        self._global_inflight += 1
        self._last[d] = now if now is not None else time.monotonic()

    def complete(self, url: str, ok: bool, throttled: bool = False):
        d = self._dom(url)
        self._inflight[d] = max(0, self._inflight.get(d, 0) - 1)
        self._global_inflight = max(0, self._global_inflight - 1)
        cur = self._limit.get(d, self._start)
        if throttled or not ok:
            self._limit[d] = max(1, cur // 2)              # back off hard
        elif ok:
            self._limit[d] = min(self.per_domain_max, cur + 1)  # ramp up slowly

    def stats(self) -> dict:
        return {"global_inflight": self._global_inflight,
                "domains_tracked": len(self._limit),
                "limits": dict(list(self._limit.items())[:20])}
