"""Rank supplied listing URLs for offline review. A score never authorizes a request or a move."""

from __future__ import annotations

import re
from collections import Counter
from urllib.parse import SplitResult, unquote, urlsplit

from rapidfuzz import fuzz

from .pages.listing_move import matches_location
from .product_canonical import _navigation_only
from .urls import SECRET, private_host

_MAX_INPUTS = 100
_MAX_RESULTS = 20
_MAX_URL = 2048
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_PRIVATE_ROUTE = re.compile(
    r"/(?:login|logout|auth|account|admin|checkout|cart|reset|private)(?:[./_-]|$)", re.I
)


def _listing(raw: str, source: SplitResult | None = None) -> SplitResult | None:
    if not isinstance(raw, str) or not 0 < len(raw) <= _MAX_URL or re.search(r"[\s\\\x00-\x1f\x7f]", raw):
        return None
    try:
        parts = urlsplit(raw)
        host = parts.netloc
        if source is None:
            if (
                parts.scheme != "https"
                or len(host) > 253
                or not _HOST.fullmatch(host)
                or private_host(host)
                or host.endswith((".local", ".internal"))
                or re.search(r"[\x00-\x1f\x7f\\]", unquote(parts.query, errors="strict"))
                or not _navigation_only(parts.query, parts.fragment)
            ):
                return None
        elif (parts.scheme, host) != (source.scheme, source.netloc) or "?" in raw or "#" in raw:
            return None
        path = unquote(parts.path, errors="strict").removesuffix("/")
        if (
            not re.fullmatch(r"/[\w./-]+", path)
            or any(piece in {"", ".", ".."} for piece in path.split("/")[1:])
            or SECRET.search(path)
            or _PRIVATE_ROUTE.search(path)
        ):
            return None
        # Legacy item codes can contain a slash. Never accept one in a proposed destination.
        if "%2f" in parts.path.lower() and (
            source is not None
            or not re.fullmatch(r"[\w.-]+%2[fF]\d+(?:\.html?)?", parts.path.rsplit("/", 1)[-1])
            or parts.path.lower().count("%2f") != 1
        ):
            return None
        return parts
    except ValueError:
        return None


def _terms(path: str) -> list[str]:
    path = re.sub(r"\.html?$", "", path, flags=re.I)
    return re.findall(r"[^\W_]+(?:\.\d+)*", path.casefold())


def _listing_text(path: str) -> str:
    # Keep a slug next to its item code. A shared category alone should not suggest a move.
    *prefix, leaf = path.strip("/").split("/")
    if prefix and "-" in prefix[-1] and re.search(r"\d", leaf):
        leaf = prefix[-1] + "/" + leaf
    return " ".join(_terms(leaf))


def _overlaps(words: set[str], candidate: str) -> bool:
    shared = words.intersection(candidate.split())
    # One generic word from a descriptive slug can also occur on an unrelated category.
    if len(words) >= 3 and len(shared) == 1:
        term = next(iter(shared))
        return len(term) >= 4 and any(c.isdigit() for c in term)
    return bool(shared)


def _changes(before: list[str], after: list[str]) -> str:
    if before == after:
        return "Matching path terms"
    left, right = Counter(before), Counter(after)
    if left == right:
        return "Path terms reordered. Check model, size and pack"
    removed = " ".join((left - right).elements())[:80] or "none"
    added = " ".join((right - left).elements())[:80] or "none"
    return f"Check route, variant or ID. Original only [{removed}], candidate only [{added}]"


def rank_candidates(original: str, candidates: list[str], *, limit: int = 5) -> list[dict]:
    """Review up to 20 distinct same-origin HTTPS paths from the first 100 supplied URLs.

    Scores measure URL similarity on a 0–100 scale. Even a perfect match needs independent
    product evidence. Nothing here selects, fetches, verifies or stores a replacement.
    """
    if type(limit) is not int or limit <= 0 or not isinstance(candidates, list):
        return []
    source = _listing(original)
    if source is None:
        return []
    path = unquote(source.path).rstrip("/")
    terms = _terms(path)
    text = _listing_text(path)
    words = set(text.split())
    encoded_slash = "%2f" in source.path.lower()
    seen = {path}
    results = []
    for url in candidates[:_MAX_INPUTS]:
        target = _listing(url, source)
        if target is None:
            continue
        other = unquote(target.path).rstrip("/")
        if other in seen:
            continue
        seen.add(other)
        proposed = _listing_text(other)
        exact = matches_location(original, url)
        if not exact and (encoded_slash or not _overlaps(words, proposed)):
            continue
        reason = _changes(terms, _terms(other))
        if exact:
            score = 100.0
            reason = f"Matching URL slug and normalized item code. {reason}"
        else:
            # A token set alone cannot distinguish an added pack or swapped size and quantity.
            similarity = fuzz.token_set_ratio(text, proposed)
            score = round((similarity + fuzz.ratio(text, proposed)) / 2, 2)
        results.append({"url": url, "score": score, "reason": f"Review only. {reason}."})
    return sorted(results, key=lambda item: (-item["score"], item["url"]))[: min(limit, _MAX_RESULTS)]
