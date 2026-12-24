"""
Semantic similarity — TF-IDF vector search over the site corpus.
================================================================
A pure-Python (zero-dependency) vector similarity engine over every site's
"feature document" (domain tokens + data fields + API path tokens + platform +
protection + selectors). It powers:

  - semantic_similar(domain): sites whose *content* resembles this one, even
    when categorical fields (platform/anti-bot) differ — e.g. two permit portals
    on different stacks still match on field vocabulary.
  - semantic_search(query): free-text search — "business license records",
    "restaurant inspections" — ranked against the corpus.

Why TF-IDF, not neural embeddings: scraper site matching is dominated by
structured jargon (field names like `apn`, `parcel_id`, API path segments like
`FeatureServer`). TF-IDF weights rare shared terms heavily and needs no model
download, no GPU, and no external AI call, honoring the
AI-agnostic contract. A neural backend can be slotted in behind the same
interface later (see `EMBEDDING_BACKENDS`).

Deterministic. No LLM.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Optional

from abom81.memory import MemoryStore, SiteMemory

# Extension point: register a neural backend here to override TF-IDF.
EMBEDDING_BACKENDS: dict = {}

_TOKEN_RE = re.compile(r"[a-z0-9]+")
# Very common tokens that carry no discriminating signal.
_STOP = {"the", "and", "for", "www", "com", "gov", "org", "net", "http", "https",
         "json", "html", "index", "page", "id", "of", "to", "in", "on", "data"}


def _split_identifier(s) -> list[str]:
    """Split snake_case / camelCase / kebab / dotted identifiers into words."""
    if not s or not isinstance(s, str):
        return []
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", s)  # camelCase
    return _TOKEN_RE.findall(s.lower())


def site_document(site: SiteMemory) -> list[str]:
    """Build the bag-of-tokens describing a site (weighted by repetition)."""
    toks: list[str] = []

    # Domain (weight ×2 — it's identifying)
    dom_toks = [t for t in _split_identifier(site.domain) if t not in _STOP]
    toks += dom_toks * 2

    # Data fields (the strongest content signal, weight ×3)
    for f in site.data_fields:
        toks += _split_identifier(f) * 3

    # API endpoint path segments
    for ep in site.api_endpoints:
        path = re.sub(r"^https?://[^/]+", "", ep)
        toks += [t for t in _split_identifier(path) if t not in _STOP]

    # Selectors (class/id names often name the content)
    for sel in site.known_selectors.values():
        toks += [t for t in _split_identifier(sel) if len(t) > 2]

    # Categorical signals as pseudo-tokens
    if site.platform and site.platform != "unknown":
        toks += [f"platform_{site.platform}"] * 2
    if site.anti_bot and site.anti_bot != "none":
        toks.append(f"antibot_{site.anti_bot}")
    if site.pagination_type and site.pagination_type != "unknown":
        toks.append(f"pag_{site.pagination_type}")

    return [t for t in toks if t]


class TfidfIndex:
    """A lazily-built TF-IDF index over all sites in a MemoryStore."""

    def __init__(self, store: MemoryStore):
        self.store = store
        self.idf: dict[str, float] = {}
        self.vectors: dict[str, dict[str, float]] = {}
        self._norm: dict[str, float] = {}
        self._built = False

    def build(self):
        docs = {d: site_document(s) for d, s in self.store.sites.items()}
        n = max(len(docs), 1)
        df: Counter = Counter()
        for toks in docs.values():
            for t in set(toks):
                df[t] += 1
        self.idf = {t: math.log((1 + n) / (1 + c)) + 1.0 for t, c in df.items()}
        self.vectors, self._norm = {}, {}
        for d, toks in docs.items():
            vec = self._vectorize(toks)
            self.vectors[d] = vec
            self._norm[d] = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        self._built = True
        return self

    def _vectorize(self, toks: list[str]) -> dict[str, float]:
        tf = Counter(toks)
        total = max(sum(tf.values()), 1)
        return {t: (c / total) * self.idf.get(t, math.log(len(self.store.sites) + 1) + 1.0)
                for t, c in tf.items()}

    @staticmethod
    def _cosine(a: dict, a_norm: float, b: dict, b_norm: float) -> float:
        # iterate the smaller vector
        if len(a) > len(b):
            a, b = b, a
            a_norm, b_norm = b_norm, a_norm
        dot = sum(w * b.get(t, 0.0) for t, w in a.items())
        return dot / (a_norm * b_norm) if a_norm and b_norm else 0.0

    def similar_to_domain(self, domain: str, limit: int) -> list[dict]:
        if not self._built:
            self.build()
        if domain not in self.vectors:
            return []
        qv, qn = self.vectors[domain], self._norm[domain]
        out = []
        for d, v in self.vectors.items():
            if d == domain:
                continue
            score = self._cosine(qv, qn, v, self._norm[d])
            if score > 0:
                out.append((score, d, v))
        out.sort(key=lambda x: x[0], reverse=True)
        return [self._result(d, v, score, qv) for score, d, v in out[:limit]]

    def search(self, query: str, limit: int) -> list[dict]:
        if not self._built:
            self.build()
        q_toks = _split_identifier(query)
        qv = self._vectorize(q_toks)
        qn = math.sqrt(sum(v * v for v in qv.values())) or 1.0
        out = []
        for d, v in self.vectors.items():
            score = self._cosine(qv, qn, v, self._norm[d])
            if score > 0:
                out.append((score, d, v))
        out.sort(key=lambda x: x[0], reverse=True)
        return [self._result(d, v, score, qv) for score, d, v in out[:limit]]

    def _result(self, domain: str, vec: dict, score: float, qv: dict) -> dict:
        site = self.store.sites[domain]
        # explain: shared terms with the highest combined weight
        shared = sorted(
            ((t, qv.get(t, 0.0) * w) for t, w in vec.items() if t in qv),
            key=lambda x: x[1], reverse=True,
        )
        top_terms = [t for t, _ in shared[:6]]
        return {
            "domain": domain,
            "similarity": round(score, 3),
            "platform": site.platform,
            "best_strategy": site.best_strategy,
            "success_rate": round(site.success_rate, 3),
            "shared_terms": top_terms,
        }


# Module-level cache keyed by store id + site count (rebuild when corpus changes)
_INDEX: Optional[TfidfIndex] = None
_INDEX_KEY: Optional[tuple] = None


def _index_for(store: MemoryStore) -> TfidfIndex:
    global _INDEX, _INDEX_KEY
    key = (id(store), len(store.sites))
    if _INDEX is None or _INDEX_KEY != key:
        _INDEX = TfidfIndex(store).build()
        _INDEX_KEY = key
    return _INDEX


def semantic_similar(store: MemoryStore, domain: str, limit: int = 5) -> list[dict]:
    """Sites whose content vocabulary resembles `domain`."""
    return _index_for(store).similar_to_domain(domain.strip().lower(), limit)


def semantic_search(store: MemoryStore, query: str, limit: int = 10) -> list[dict]:
    """Free-text search over the site corpus (e.g. 'restaurant inspections')."""
    return _index_for(store).search(query, limit)


def hybrid_similar(store: MemoryStore, domain: str, limit: int = 5) -> list[dict]:
    """
    Blend categorical scoring (memory.similar_sites_scored) with semantic
    (TF-IDF) similarity. Categorical captures 'same protection profile';
    semantic captures 'same kind of data'. Together they beat either alone.
    """
    domain = domain.strip().lower()
    cat = {r["domain"]: r for r in store.similar_sites_scored(domain, limit=limit * 3)}
    sem = {r["domain"]: r for r in semantic_similar(store, domain, limit=limit * 3)}

    # normalize each to 0..1 then sum
    cat_max = max((r["score"] for r in cat.values()), default=1.0) or 1.0
    merged = {}
    for d, r in cat.items():
        merged[d] = {"domain": d, "cat": r["score"] / cat_max, "sem": 0.0,
                     "platform": r["platform"], "best_strategy": r["best_strategy"],
                     "success_rate": r["success_rate"], "why": r.get("why", {}),
                     "shared_terms": []}
    for d, r in sem.items():
        m = merged.setdefault(d, {"domain": d, "cat": 0.0, "sem": 0.0,
                                  "platform": r["platform"], "best_strategy": r["best_strategy"],
                                  "success_rate": r["success_rate"], "why": {}, "shared_terms": []})
        m["sem"] = r["similarity"]
        m["shared_terms"] = r["shared_terms"]
    for m in merged.values():
        m["score"] = round(0.5 * m["cat"] + 0.5 * m["sem"], 3)
    ranked = sorted(merged.values(), key=lambda x: x["score"], reverse=True)
    return ranked[:limit]
