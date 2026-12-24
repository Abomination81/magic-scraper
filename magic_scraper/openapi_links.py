"""Join actual exchanges to declared response Links and hand GETs to discovery policy."""

import hashlib

from .apis import Candidate
from .openapi_contracts import snapshots, node_id as declaration_id
from .openapi_exchange_state import record, save, load, exchange, summary
from .openapi_expressions import Exchange
from .openapi_link_values import bind_link
from .openapi_runtime import match_exchange, response_links
from .urls import digest


def usable_missing_response(status, body, headers=None, *, truncated=False):
    """A missing resource can supply a Link without making the resource usable."""
    if truncated or status not in (404, 410):
        return False
    from .transport import classify

    pairs = headers.items() if isinstance(headers, dict) else headers or []
    normalized = {}
    for name, value in pairs:
        name = name.lower()
        if name == "cf-mitigated" and value.lower() == "challenge":
            return False
        normalized[name] = value
    # Examine the payload gates separately: classify(404/410, ...) deliberately
    # reports not_found before checking body/header challenges. Keep that original
    # observation and status; this check only admits optional relationship evidence.
    return classify(200, body, normalized.get("content-type", ""), normalized) == "accessible"


def observe_missing(discovery, observation, depth):
    if observation.state != "not_found" or not usable_missing_response(
        observation.status_code,
        observation.body,
        observation.response_header_pairs or observation.headers,
        truncated=observation.truncated,
    ):
        return
    observe(
        discovery,
        observation.url,
        "GET",
        observation.status_code,
        observation.body,
        request_headers=observation.request_header_pairs,
        response_headers=observation.response_header_pairs,
        depth=depth,
    )


def recovery_targets(discovery, trusted):
    """Yield scoped targets linked to actual responses from trusted source URLs."""
    from .urls import safe_url

    trusted = {safe_url(url) for url in trusted}
    nodes = discovery.graph.nodes
    by_source = {}
    for edge in discovery.graph.edges.values():
        by_source.setdefault(edge.source, []).append(edge)
    for node in nodes.values():
        if node.kind != "openapi_exchange" or node.url not in trusted:
            continue
        if node.attributes["exchange_summary"]["depth"] + 1 > discovery.request.max_depth:
            continue
        for edge in by_source.get(node.id, []):
            if edge.relation != "evaluates_response_link":
                continue
            binding = nodes[edge.target]
            if binding.kind != "openapi_link_binding" or not binding.attributes.get("resolved"):
                continue
            urls = binding.attributes["result"]["urls"]
            for resolved in by_source.get(binding.id, []):
                if resolved.relation != "resolves_to":
                    continue
                target = nodes[resolved.target]
                if (
                    target.url in urls
                    and target.kind in {"page", "frame", "data", "api"}
                    and discovery.transport.in_scope(target.url)
                ):
                    yield target.url


def notice(discovery, url, reason):
    """Unsupported optional relationships are evidence, not perpetually pending jobs."""
    if len(discovery.graph.nodes) >= 10000:
        discovery.defer(url, "openapi_notice_graph_limit")
        return
    proof = discovery.graph.proof(url, "openapi_runtime_unresolved", reason)
    discovery.graph.node(
        "openapi_notice", url, key=url + "|" + reason, state="observed", evidence=proof, reason=reason
    )


def observe(
    discovery,
    url,
    method,
    status,
    body,
    *,
    depth=0,
    ingress="http",
    request_body="",
    request_headers=None,
    response_headers=None,
):
    if not discovery.transport.in_scope(url):
        return
    try:
        value = record(
            url,
            method,
            status,
            body,
            request_body=request_body,
            request_headers=request_headers,
            response_headers=response_headers,
            depth=depth,
            ingress=ingress,
        )
    except ValueError as exc:
        notice(discovery, url, "openapi_exchange_" + str(exc))
        return
    # Retain useful JSON exchanges; header-only exchanges need an existing declaration.
    if not value["bodies"] and not any(n.kind == "openapi_contract" for n in discovery.graph.nodes.values()):
        return
    from .request_templates import encode

    raw = encode(value).encode()
    reference = hashlib.sha256(raw).hexdigest()
    ident = digest("openapi_exchange|" + reference)
    if ident not in discovery.graph.nodes:
        retained = [n for n in discovery.graph.nodes.values() if n.kind == "openapi_exchange"]
        if (
            len(retained) >= min(1000, discovery.request.max_operations * 10)
            or len(discovery.graph.nodes) >= 10000
        ):
            discovery.defer(url, "openapi_exchange_count_limit")
            return
        if sum(n.attributes["retained_bytes"] for n in retained) + len(raw) > min(
            20_000_000, discovery.request.max_total_bytes
        ):
            discovery.defer(url, "openapi_exchange_byte_limit")
            return
        reference, size = save(value, discovery.request.requests_dir)
        proof = discovery.graph.proof(
            url, "openapi_observed_exchange", reference, content_hash=value["source_sha256"]
        )
        discovery.graph.node(
            "openapi_exchange",
            url,
            key=reference,
            state="observed",
            evidence=proof,
            exchange_ref=reference,
            exchange_summary=summary(value),
            retained_bytes=size,
        )
    resolve(discovery, [ident])


def resolve(discovery, identities=None):
    contracts = list(snapshots(discovery.graph.nodes.values()))
    if not contracts:
        return
    catalog_key = digest("|".join(sorted(c["id"] for c in contracts)))
    nodes = (
        [discovery.graph.nodes[k] for k in identities]
        if identities is not None
        else [n for n in discovery.graph.nodes.values() if n.kind == "openapi_exchange"]
    )
    for node in nodes:
        public = node.attributes["exchange_summary"]
        matched = match_exchange(contracts, Exchange(public["url"], public["method"], public["status"]))
        if not matched.found:
            if matched.reason != "operation_match_missing":
                notice(discovery, node.url, "openapi_link_" + matched.reason)
            continue
        links = response_links(matched.value, public["status"])
        if not links.found or not links.value:
            continue
        value = load(node.attributes["exchange_ref"], discovery.request.requests_dir)
        if summary(value) != public:
            raise ValueError("OpenAPI exchange summary differs from private evidence")
        actual = exchange(value)
        for link in links.value:
            identity = "|".join(
                (node.attributes["exchange_ref"], catalog_key, matched.value.contract["id"], link["pointer"])
            )
            binding_id = digest("openapi_link_binding|" + identity)
            if binding_id in discovery.graph.nodes:
                continue
            if len(discovery.graph.nodes) >= 9998:
                discovery.defer(node.url, "openapi_link_graph_limit")
                return
            result = bind_link(matched.value, link, actual)
            proof = discovery.graph.proof(
                node.url,
                "openapi_response_link",
                link["pointer"],
                content_hash=node.attributes["exchange_ref"],
            )
            binding_id = discovery.graph.node(
                "openapi_link_binding",
                node.url,
                key=identity,
                evidence=proof,
                exchange_ref=node.attributes["exchange_ref"],
                catalog_key=catalog_key,
                contract_ids=sorted(c["id"] for c in contracts),
                contract_id=matched.value.contract["id"],
                link_pointer=link["pointer"],
                resolved=result.found,
                result=result.value if result.found else {},
                reason=result.reason,
            )
            discovery.graph.link(node.id, binding_id, "evaluates_response_link", proof)
            declared = declaration_id(matched.value.contract, link)
            discovery.graph.link(declared, binding_id, "bound_by_observation", proof)
            if not result.found:
                continue
            for url in result.value["urls"]:
                depth = min(13, value["depth"] + 1)
                if depth > discovery.request.max_depth:
                    resource = discovery.graph.node("api", url, evidence=proof)
                    discovery.graph.link(binding_id, resource, "resolves_to", proof)
                    discovery.defer(url, "openapi_link_depth_limit")
                    continue
                op = discovery.add_api(Candidate(url), node.url, proof, binding_id)
                if op:
                    refs = op.request_shape.setdefault("openapi_response_links", [])
                    lineage = {
                        "exchange_ref": node.attributes["exchange_ref"],
                        "binding_node": binding_id,
                        "depth": depth,
                    }
                    if lineage not in refs:
                        refs.append(lineage)
                    discovery.catalog.sync(op)
                # Enqueue retains the normal scope/depth/write policy and download classification.
                if discovery.request.probe_apis:
                    discovery.enqueue(url, depth, "api", binding_id, "resolves_to", proof)


def validate_node(node, directory=None):
    if node["kind"] != "openapi_exchange":
        return
    attrs = node["attributes"]
    value = load(attrs["exchange_ref"], directory)
    from .request_templates import encode
    from .urls import safe_url

    if (
        node["id"] != digest("openapi_exchange|" + attrs["exchange_ref"])
        or attrs["exchange_summary"] != summary(value)
        or node["url"] != safe_url(value["url"])
        or node["state"] != "observed"
        or attrs["retained_bytes"] != len(encode(value).encode())
    ):
        raise ValueError("OpenAPI exchange graph projection changed")


def restore(discovery, store):
    """Carry bounded declaration/exchange evidence across one-resource frontier parsers."""
    from .models import Node, Edge, Evidence

    wanted = {}
    for node in store.rows("node"):
        if node["kind"].startswith("openapi_") or node["kind"] in {"webhook", "callback"}:
            wanted[node["id"]] = Node.model_validate(node)
    discovery.graph.nodes.update(wanted)
    proofs = {p for node in wanted.values() for p in node.evidence_ids}
    for edge in store.rows("edge"):
        if edge["source"] in wanted and edge["target"] in wanted:
            discovery.graph.edges[(edge["source"], edge["target"], edge["relation"])] = Edge.model_validate(
                edge
            )
            proofs.update(edge["evidence_ids"])
    for proof in proofs:
        discovery.graph.evidence[proof] = Evidence.model_validate(store.read("evidence", proof))


def validate_bindings(nodes, get_node, get_proof, get_edge, directory=None):
    """Recompute binding results from retained exchanges and the originally known contracts."""
    from .urls import clean

    contracts = {c["id"]: c for c in snapshots(nodes)}
    for node in nodes:
        node = node.model_dump() if hasattr(node, "model_dump") else node
        if node["kind"] != "openapi_link_binding":
            continue
        attrs = node["attributes"]
        ids = attrs.get("contract_ids", [])
        if ids != sorted(set(ids)) or not ids or any(key not in contracts for key in ids):
            raise ValueError("OpenAPI binding contract set changed")
        known = [contracts[key] for key in ids]
        catalog_key = digest("|".join(ids))
        reference = attrs["exchange_ref"]
        exchange_node = get_node(digest("openapi_exchange|" + reference))
        if exchange_node is None:
            raise ValueError("OpenAPI binding exchange is missing")
        validate_node(exchange_node, directory)
        value = load(reference, directory)
        observed = exchange(value)
        matched = match_exchange(known, observed)
        if not matched.found or attrs["contract_id"] != matched.value.contract["id"]:
            raise ValueError("OpenAPI binding operation match changed")
        links = response_links(matched.value, observed.status)
        selected = (
            [link for link in links.value if link["pointer"] == attrs["link_pointer"]] if links.found else []
        )
        if len(selected) != 1:
            raise ValueError("OpenAPI binding response Link changed")
        link = selected[0]
        result = bind_link(matched.value, link, observed)
        identity = "|".join((reference, catalog_key, matched.value.contract["id"], link["pointer"]))
        if (
            node["id"] != digest("openapi_link_binding|" + identity)
            or attrs["catalog_key"] != catalog_key
            or attrs["resolved"] != result.found
            or attrs["reason"] != result.reason
            or attrs["result"] != clean(result.value if result.found else {})
            or node["state"] != "candidate"
            or node["url"] != exchange_node["url"]
        ):
            raise ValueError("OpenAPI binding result differs from observed evidence")
        if (
            get_edge(exchange_node["id"], node["id"], "evaluates_response_link") is None
            or get_edge(declaration_id(matched.value.contract, link), node["id"], "bound_by_observation")
            is None
        ):
            raise ValueError("OpenAPI binding lineage is missing")
        proofs = [get_proof(key) for key in node["evidence_ids"]]
        if not any(
            p
            and p["method"] == "openapi_response_link"
            and p["content_hash"] == reference
            and p["locator"] == link["pointer"]
            and p["source_url"] == node["url"]
            for p in proofs
        ):
            raise ValueError("OpenAPI binding evidence is missing")
