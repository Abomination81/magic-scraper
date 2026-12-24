"""Recover logical resources, with explicit identity and populated-field gates."""

from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import unquote, urlsplit
from .discovery import Discovery
from .graph import Store
from .models import DiscoveryRequest, RecoveryRequest
from .transport import Transport
from .urls import digest, field_key, normalize_url, private_host, resource_identity, safe_url


def publisher_domain(url):
    """Use the bundled public/private suffix list; never trust a shared TLD."""
    import tldextract

    host = urlsplit(url).hostname or ""
    if private_host(host):
        return host
    extracted = tldextract.TLDExtract(suffix_list_urls=(), cache_dir=None, include_psl_private_domains=True)(
        host
    )
    return extracted.top_domain_under_public_suffix or host


class WebSearch:
    async def search(self, query: str, limit=5):
        def run():
            from ddgs import DDGS

            return DDGS(timeout=8).text(query, max_results=limit)

        return await asyncio.wait_for(asyncio.to_thread(run), timeout=12)


def identity_key(request: RecoveryRequest):
    identity = resource_identity(request.url)
    # Publisher scope prevents colliding workbooks on unrelated organizations.
    namespace = request.publisher or urlsplit(request.url).hostname
    return digest(json.dumps({"publisher": namespace, "identity": identity or request.url}, sort_keys=True))


def queries_for(request: RecoveryRequest):
    identity = resource_identity(request.url)
    exact = " ".join(f'"{v}"' for k, v in identity.items() if k != "platform")
    title = request.title or " ".join(unquote(urlsplit(request.url).path).strip("/").split("/")[-2:])
    publisher = request.publisher or (urlsplit(request.url).hostname or "")
    return list(
        dict.fromkeys(
            q.strip()
            for q in [
                f"{exact} {request.publisher}" if exact else "",
                f'"{title}" {publisher}' if title else "",
            ]
            if q.strip()
        )
    )[:2]


def candidate_fields(discovery: Discovery, url: str) -> set[str]:
    graph = discovery.graph
    roots = [
        node.id
        for node in graph.nodes.values()
        if node.url == safe_url(url) and node.kind in ("page", "frame", "data", "api")
    ]
    seen, todo, fields = set(), list(roots), set()
    allowed = {"embeds", "redirects_to", "calls_api", "references_api", "loads_asset"}
    while todo:
        key = todo.pop()
        if key in seen:
            continue
        seen.add(key)
        node = graph.nodes[key]
        for page, observed in discovery.page_fields.items():
            if safe_url(page) == node.url:
                fields.update(observed)
        if node.kind == "api":
            operation = discovery.catalog.operations.get(node.attributes.get("operation_id"))
            if operation and operation.state in ("observed", "validated"):
                fields.update(operation.populated_fields)
        todo.extend(
            edge.target for edge in graph.edges.values() if edge.source == key and edge.relation in allowed
        )
    return fields


def evaluate_candidate(
    discovery: Discovery, request: RecoveryRequest, url: str, trusted: bool, origin_hint: str
) -> dict:
    identity = resource_identity(request.url)
    observations = [o for o in discovery.observations if o["requested_url"] == safe_url(url)]
    accessible_observation = next((o for o in observations if o["state"] == "accessible"), None)
    effective_url = (
        accessible_observation["url"]
        if accessible_observation and accessible_observation["redirects"]
        else url
    )
    candidate_identity = resource_identity(effective_url)
    exact = bool(identity and candidate_identity == identity)
    title = discovery.page_titles.get(effective_url, discovery.page_titles.get(url, ""))
    required_tokens = set(re.findall(r"[a-z0-9]{3,}", request.title.lower()))
    seen_tokens = set(re.findall(r"[a-z0-9]{3,}", title.lower()))
    title_match = bool(required_tokens and len(required_tokens & seen_tokens) / len(required_tokens) >= 0.6)
    matched_identity = exact if identity else title_match
    fields = candidate_fields(discovery, url)
    normalized = {field_key(f.rsplit(".", 1)[-1]) for f in fields}
    missing = [f for f in request.required_fields if field_key(f) not in normalized]
    accessible = any(o["state"] == "accessible" for o in observations)
    if not accessible:
        accessible = any(
            n.url == safe_url(url) and n.attributes.get("rendered") for n in discovery.graph.nodes.values()
        ) and bool(fields)
    reasons = []
    if not matched_identity:
        reasons.append("stable_resource_identity_mismatch" if identity else "resource_title_not_verified")
    if not trusted:
        reasons.append("publisher_relationship_unverified")
    if not accessible:
        reasons.append("resource_not_usable")
    if missing:
        reasons.append("required_fields_missing_or_unpopulated")
    score = (35 if matched_identity else 0) + (20 if trusted else 0) + (20 if accessible else 0)
    score += round(25 * (1 - len(missing) / len(request.required_fields))) if request.required_fields else 25
    return {
        "url": safe_url(url),
        "origin": origin_hint,
        "identity": candidate_identity,
        "title": title,
        "effective_url": safe_url(effective_url),
        "score": score,
        "accepted": not reasons,
        "reasons": reasons,
        "populated_fields": sorted(fields),
        "missing_fields": missing,
        "field_coverage": "sample_only" if request.required_fields else "not_requested",
        "publisher_relationship_verified": trusted,
    }


async def resolve(
    request: RecoveryRequest,
    *,
    store: Store | None = None,
    search_provider=None,
    transport: Transport | None = None,
) -> dict:
    supplied = set(request.candidate_urls)
    trusted = {request.url, *request.seed_urls, *supplied}
    candidates = {request.url: "original", **{u: "supplied" for u in supplied}}
    if store:
        cached = store.alias(identity_key(request))
        if cached:
            candidates[cached["url"]] = "saved_alias_revalidated"
            trusted.add(cached["url"])
    searches, warnings = [], []
    if request.search:
        provider = search_provider or WebSearch()
        for query in queries_for(request):
            try:
                results = await provider.search(query, 5)
                searches.append({"query": query, "results": len(results)})
                for result in results:
                    url = result.get("href") or result.get("url")
                    if isinstance(url, str):
                        try:
                            url = normalize_url(url)
                        except ValueError:
                            continue
                        candidates.setdefault(url, "search_result")
                        if publisher_domain(url) == publisher_domain(request.url):
                            trusted.add(url)
            except Exception as exc:
                warnings.append({"reason": "search_failed", "type": type(exc).__name__})
    if not request.seed_urls and not request.title and not resource_identity(request.url):
        warnings.append(
            {
                "reason": "no_stable_identity_or_title",
                "detail": "Supply a resource title or publisher catalog for reliable recovery.",
            }
        )
    policy = DiscoveryRequest.model_validate(
        {k: v for k, v in request.model_dump().items() if k in DiscoveryRequest.model_fields}
    )
    own_transport = transport is None
    transport = transport or Transport(policy)
    discovery = Discovery(policy, transport=transport)
    # Public search results are inspected as bounded candidates, never considered authoritative merely due to TLD.
    ordered = list(candidates)[: request.max_candidates]
    for url in ordered:
        transport.hosts.add(urlsplit(url).netloc)
    discovery.request.seed_urls = list(dict.fromkeys([*request.seed_urls, *ordered[1:]]))[:30]
    try:
        # Leave capacity for the replacement: a large catalog must not consume
        # the entire run before its cross-host resource can be verified.
        page_budget, request_budget = discovery.request.max_pages, transport.policy.max_requests
        browser_mode = discovery.request.browser
        discovery.request.max_pages = max(1, min(8, page_budget // 2))
        transport.policy.max_requests = max(1, request_budget // 2)
        discovery.request.browser = "off"
        try:
            await discovery.run()
        finally:
            discovery.request.max_pages = page_budget
            transport.policy.max_requests = request_budget
            discovery.request.browser = browser_mode
        original_identity = resource_identity(request.url)

        def ranked():
            return sorted(
                candidates,
                key=lambda u: (
                    resource_identity(u) == original_identity if original_identity else False,
                    u in trusted,
                    candidates[u] == "original",
                ),
                reverse=True,
            )

        # Follow publisher evidence through catalog -> detail -> frame/redirect chains.
        # Every round shares one request/page budget; a new hostname is never blanket-trusted.
        for _ in range(min(request.max_depth + 1, 6)):
            trusted_before = set(trusted)
            publisher_nodes = {
                n.id for n in discovery.graph.nodes.values() if n.url in {safe_url(u) for u in trusted}
            }
            related = set()
            from .openapi_links import recovery_targets

            for url in recovery_targets(discovery, trusted_before):
                trusted.add(url)
                candidates.setdefault(url, "observed_response_link")
                related.add(url)
            for edge in list(discovery.graph.edges.values()):
                if edge.source not in publisher_nodes or edge.relation not in (
                    "links_to",
                    "embeds",
                    "redirects_to",
                ):
                    continue
                node = discovery.graph.nodes[edge.target]
                url = node.url
                if not url.startswith(("http://", "https://")):
                    continue
                trusted.add(url)
                title_match = request.title and any(
                    t in (url + node.label).lower() for t in request.title.lower().split() if len(t) > 3
                )
                if resource_identity(url) or title_match or edge.relation in ("embeds", "redirects_to"):
                    candidates.setdefault(url, "publisher_link")
                    related.add(url)
            ranked_urls = ranked()[: request.max_candidates]
            for url in ranked_urls:
                if url in related and not any(
                    o["requested_url"] == safe_url(url) for o in discovery.observations
                ):
                    transport.hosts.add(urlsplit(url).netloc)
                    discovery.visited.discard((url, "page"))
                    discovery.queued.discard((url, "page"))
                    discovery.enqueue(url)
                if url != request.url and url in trusted and resource_identity(url) == original_identity:
                    discovery.browser_targets.append(url)
            new_browser_target = (
                request.browser != "off"
                and len(discovery.browser_visited) < request.max_browser_pages
                and any(u not in discovery.browser_visited for u in discovery.browser_targets)
            )
            if discovery.queue or new_browser_target:
                await discovery.run()
            elif trusted == trusted_before:
                break
        ranked_urls = ranked()
        evaluated = [
            evaluate_candidate(discovery, request, u, u in trusted, candidates[u])
            for u in ranked_urls[: request.max_candidates]
        ]
        evaluated.sort(key=lambda row: (row["accepted"], row["score"]), reverse=True)
        accepted = {row["effective_url"]: row for row in evaluated if row["accepted"]}
        original = next(
            (row for row in evaluated if row["url"] == safe_url(request.url) and row["accepted"]), None
        )
        selected = original or (next(iter(accepted.values())) if len(accepted) == 1 else None)
        if selected is None and len(accepted) > 1:
            warnings.append(
                {"reason": "ambiguous_observed_replacements", "accepted_candidates": len(accepted)}
            )
        result = discovery.report()
        result["discovery_status"] = result["status"]
        result.update(
            {
                "status": "recovered" if selected else "unresolved",
                "original_url": safe_url(request.url),
                "selected_url": selected["effective_url"] if selected else None,
                "resource_identity": resource_identity(request.url),
                "required_fields": request.required_fields,
                "candidates": evaluated,
                "searches": searches,
            }
        )
        result["warnings"].extend(warnings)
        if len(candidates) > request.max_candidates:
            result["warnings"].append(
                {"reason": "candidate_limit", "unevaluated": len(candidates) - request.max_candidates}
            )
        if selected and store:
            store.save_alias(identity_key(request), selected["effective_url"], selected)
        return result
    finally:
        if own_transport:
            await transport.close()
