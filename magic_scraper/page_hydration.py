"""Deterministic extraction of modern SSR/hydration payloads and CMS API links without JS execution."""

from __future__ import annotations

from collections import defaultdict
import json
import re
from typing import Any

from .page_sources import AUXILIARY_COLLECTION_KEYS, PRIMARY_COLLECTION_KEYS
from .urls import normalize_url, origin, safe_url

MAX_SCRIPT_SCAN = 250
MAX_TOTAL_HYDRATION_BYTES = 4_000_000
MAX_DEVALUE_NODES = 50_000

_WINDOW_STATE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("remix_context", re.compile(r"(?:window\.)?__remixContext\s*=\s*(?=\{)")),
    ("apollo_state", re.compile(r"(?:window\.)?__APOLLO_STATE__\s*=\s*(?=\{)")),
    ("react_query", re.compile(r"(?:window\.)?(?:__REACT_QUERY_STATE__|__DEHYDRATED_STATE__)\s*=\s*(?=\{)")),
    ("preloaded_state", re.compile(r"(?:window\.)?(?:__PRELOADED_STATE__|__INITIAL_DATA__|__STATE__)\s*=\s*(?=\{)")),
)

_RSC_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[\s*1\s*,\s*("(?:\\.|[^"\\])*")\s*\]\)')
_DEVALUE_WRAPPERS = frozenset({"ShallowReactive", "Reactive", "Ref", "ShallowRef", "EmptyRef", "EmptyShallowRef"})


def _record_richness(rows: list[dict[str, Any]]) -> float:
    sample = rows[:25]
    if not sample:
        return 0.0
    avg_keys = sum(len(r) for r in sample) / len(sample)
    return len(rows) * max(1.0, avg_keys)


def _is_record_list(value: Any) -> bool:
    return (
        isinstance(value, list)
        and len(value) >= 1
        and all(isinstance(item, dict) and item for item in value[:50])
        and all(isinstance(item, dict) for item in value)
    )


def _walk_best_arrays(
    obj: Any,
    path: str = "",
    depth: int = 0,
    out: list[tuple[str, str, list[dict[str, Any]]]] | None = None,
) -> list[tuple[str, str, list[dict[str, Any]]]]:
    if out is None:
        out = []
    if depth > 10 or len(out) >= 40:
        return out
    if isinstance(obj, dict):
        for key, value in obj.items():
            if not isinstance(key, str):
                continue
            low = key.lower()
            if low in AUXILIARY_COLLECTION_KEYS or key.startswith("$"):
                continue
            child_path = f"{path}/{key}"
            if _is_record_list(value):
                out.append((child_path, key, value))
            elif isinstance(value, (dict, list)):
                _walk_best_arrays(value, child_path, depth + 1, out)
    elif isinstance(obj, list):
        if _is_record_list(obj):
            out.append((path or "/", "", obj))
        else:
            for idx, item in enumerate(obj[:60]):
                if isinstance(item, (dict, list)):
                    _walk_best_arrays(item, f"{path}/{idx}", depth + 1, out)
    return out


def _pick_best_array(candidates: list[tuple[str, str, list[dict[str, Any]]]]) -> tuple[str, list[dict[str, Any]]]:
    if not candidates:
        return "", []

    def score(item: tuple[str, str, list[dict[str, Any]]]):
        _, key, rows = item
        return (
            len(rows) >= 2,
            key.lower() in PRIMARY_COLLECTION_KEYS,
            _record_richness(rows),
            len(rows),
        )

    best_path, _, best_rows = max(candidates, key=score)
    return best_path, best_rows


def _decode_nuxt_devalue(pool: list[Any]) -> Any:
    if not isinstance(pool, list) or not pool:
        return None
    budget = [MAX_DEVALUE_NODES]
    memo: dict[int, Any] = {}

    def resolve(node: Any, depth: int, active: set[int]) -> Any:
        if depth > 16 or budget[0] <= 0:
            return None
        budget[0] -= 1
        if isinstance(node, dict):
            out = {}
            for k, v in node.items():
                if isinstance(v, int) and 0 <= v < len(pool):
                    out[k] = deref(v, depth + 1, active)
                else:
                    out[k] = resolve(v, depth + 1, active)
            return out
        if isinstance(node, list):
            if len(node) == 2 and isinstance(node[0], str) and node[0] in _DEVALUE_WRAPPERS:
                if isinstance(node[1], int) and 0 <= node[1] < len(pool):
                    return deref(node[1], depth + 1, active)
                return resolve(node[1], depth + 1, active)
            if node and node[0] == "Set":
                return [
                    deref(x, depth + 1, active) if isinstance(x, int) and 0 <= x < len(pool) else resolve(x, depth + 1, active)
                    for x in node[1:]
                ]
            return [
                deref(x, depth + 1, active) if isinstance(x, int) and 0 <= x < len(pool) else resolve(x, depth + 1, active)
                for x in node
            ]
        return node

    def deref(idx: int, depth: int, active: set[int]) -> Any:
        if idx in memo:
            return memo[idx]
        if idx in active or not (0 <= idx < len(pool)):
            return None
        active.add(idx)
        val = resolve(pool[idx], depth, active)
        active.discard(idx)
        memo[idx] = val
        return val

    return deref(0, 0, set())


def _extract_apollo_entities(state: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for key, val in state.items():
        if key == "ROOT_QUERY" or not isinstance(val, dict):
            continue
        typename = val.get("__typename")
        if isinstance(typename, str) and typename and typename.lower() not in AUXILIARY_COLLECTION_KEYS:
            cleaned = {k: v for k, v in val.items() if not k.startswith("__")}
            if cleaned:
                groups[typename].append(cleaned)
    if not groups:
        return "", []
    best_type = max(groups, key=lambda t: (len(groups[t]) >= 2, _record_richness(groups[t])))
    return f"/__APOLLO_STATE__/{best_type}", groups[best_type]


def _extract_react_query(state: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    queries = state.get("queries")
    if not isinstance(queries, list):
        return "", []
    candidates: list[tuple[str, str, list[dict[str, Any]]]] = []
    for idx, q in enumerate(queries[:40]):
        if not isinstance(q, dict):
            continue
        qstate = q.get("state")
        if isinstance(qstate, dict) and "data" in qstate:
            _walk_best_arrays(qstate["data"], f"/queries/{idx}/state/data", 0, candidates)
    return _pick_best_array(candidates)


def _extract_rsc_stream(chunks: list[str]) -> tuple[str, list[dict[str, Any]]]:
    payload = "".join(chunks)
    if len(payload) > MAX_TOTAL_HYDRATION_BYTES:
        payload = payload[:MAX_TOTAL_HYDRATION_BYTES]
    candidates: list[tuple[str, str, list[dict[str, Any]]]] = []
    decoder = json.JSONDecoder()
    for line in payload.splitlines():
        colon = line.find(":")
        if colon <= 0 or colon > 12:
            continue
        body = line[colon + 1 :].lstrip()
        if not body or body[0] not in "{[":
            continue
        try:
            parsed, _ = decoder.raw_decode(body)
        except (ValueError, RecursionError):
            continue
        _walk_best_arrays(parsed, f"/rsc/{line[:colon]}", 0, candidates)
    return _pick_best_array(candidates)


def mine_hydration_and_apis(soup, url: str, page) -> list[dict[str, Any]]:
    """Extract structured datasets from Next.js RSC, Nuxt 3, Remix, Apollo, React Query, and CMS API links."""
    best_rows: list[dict[str, Any]] = []
    best_score = (False, 0.0)
    rsc_chunks: list[str] = []
    scanned_bytes = 0
    decoder = json.JSONDecoder()

    def consider(source_name: str, row_path: str, rows: list[dict[str, Any]]):
        nonlocal best_rows, best_score
        if not rows:
            return
        page.sections.setdefault("embedded", []).append(
            {"source": source_name, "row_path": row_path, "count": len(rows)}
        )
        score = (len(rows) >= 2, _record_richness(rows))
        if score > best_score:
            best_score = score
            best_rows = rows

    for script in soup.find_all("script", limit=MAX_SCRIPT_SCAN):
        text = script.string or ""
        if not text:
            continue
        scanned_bytes += len(text)
        if scanned_bytes > MAX_TOTAL_HYDRATION_BYTES:
            break

        script_id = (script.get("id") or "").strip()
        if script_id == "__NUXT_DATA__":
            try:
                raw = json.loads(text)
                if isinstance(raw, list):
                    materialized = _decode_nuxt_devalue(raw)
                    path, rows = _pick_best_array(_walk_best_arrays(materialized, "/__NUXT_DATA__"))
                    consider("nuxt_data", path, rows)
            except (ValueError, RecursionError):
                pass
            continue

        if "self.__next_f.push" in text:
            for match in _RSC_PUSH_RE.finditer(text):
                try:
                    rsc_chunks.append(json.loads(match.group(1)))
                except ValueError:
                    continue

        for name, pattern in _WINDOW_STATE_PATTERNS:
            match = pattern.search(text)
            if not match:
                continue
            try:
                obj, _ = decoder.raw_decode(text, match.end())
            except (ValueError, RecursionError):
                continue
            if not isinstance(obj, dict):
                continue
            if name == "apollo_state":
                path, rows = _extract_apollo_entities(obj)
                consider("apollo_state", path, rows)
            elif name == "react_query":
                path, rows = _extract_react_query(obj)
                consider("react_query", path, rows)
            else:
                path, rows = _pick_best_array(_walk_best_arrays(obj, f"/{name}"))
                consider(name, path, rows)

    if rsc_chunks:
        path, rows = _extract_rsc_stream(rsc_chunks)
        consider("nextjs_rsc", path, rows)

    base_origin = origin(url)
    seen_apis: set[str] = set()
    apis: list[dict[str, str]] = []
    for link in soup.find_all("link", href=True, limit=200):
        rels = {r.lower() for r in (link.get("rel") or [])}
        mime = (link.get("type") or "").split(";", 1)[0].strip().lower()
        kind = ""
        if "https://api.w.org/" in rels:
            kind = "wp_json"
        elif "alternate" in rels and mime in ("application/json", "application/vnd.api+json"):
            kind = "alternate_json"
        if not kind:
            continue
        try:
            target = normalize_url(link["href"], url)
        except ValueError:
            continue
        if origin(target) != base_origin:
            continue
        cleaned = safe_url(target)
        if cleaned and cleaned not in seen_apis:
            seen_apis.add(cleaned)
            apis.append({"url": cleaned, "kind": kind, "source": "link_tag"})
    if apis:
        page.sections["apis"] = apis

    return best_rows
