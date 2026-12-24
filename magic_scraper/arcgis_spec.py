"""Recognize documented ArcGIS resources without assuming their responses are valid."""

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

RESOURCE = re.compile(r"/(?:FeatureServer|MapServer)(?:/\d+)?/?$", re.I)
LAYER = re.compile(r"/(?:FeatureServer|MapServer)/\d+(?:/query)?/?$", re.I)


def is_layer(url):
    return bool(LAYER.search(urlsplit(url).path))


def attachment_capabilities(data):
    advanced = data.get("advancedQueryCapabilities") or {}
    if not isinstance(advanced, dict):
        raise ValueError("Malformed ArcGIS capability metadata")
    available = data.get("hasAttachments")
    if available is not None and type(available) is not bool:
        raise ValueError("Malformed ArcGIS attachment capability")
    return {
        "available": available,
        "query": advanced.get("supportsQueryAttachments") is True,
        "count": advanced.get("supportsQueryAttachmentsCountOnly") is True,
        "pagination": advanced.get("supportsPagination") is True,
    }


def source_parameters(source):
    """Read a completed source's form selection from its committed, original body."""
    params = {k.lower(): v for k, v in parse_qsl(urlsplit(source.report["recipe"]["url"]).query)}
    state = source.meta("state")
    plan = state["plan"]
    if plan.get("body_encoding") == "form":
        import hashlib
        from .arcgis_credentials import form_body
        from .request_templates import encode

        body = form_body(source.meta("arcgis").get("form_parameters"))
        if plan.get("request_ref"):
            raw = encode({"url": plan["url"], "method": "POST", "body": body, "body_encoding": "form"})
            if hashlib.sha256(raw.encode()).hexdigest() != plan["request_ref"]:
                raise ValueError("ArcGIS source form differs from its private template")
        elif body != plan.get("form_body"):
            raise ValueError("ArcGIS source form differs from its recipe")
        for key, value in body.items():
            if key.lower() in params:
                raise ValueError("ArcGIS source has ambiguous query/form parameters")
            params[key.lower()] = value
    return params


def json_resource(url):
    parts = urlsplit(url)
    if RESOURCE.search(parts.path):
        params = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.lower() != "f"]
        return urlunsplit(parts._replace(query=urlencode([*params, ("f", "json")])))
    return url


def inspect(discovery, data, url, depth, parent, content_hash):
    from .apis import Candidate

    if not isinstance(data, dict) or data.get("error"):
        return False
    parts = urlsplit(url)
    if not RESOURCE.search(parts.path):
        # Published item metadata and Web Map layer references expose the underlying services.
        roots = (
            list(data.get("operationalLayers") or [])
            if isinstance(data.get("operationalLayers"), list)
            else []
        )
        if data.get("type") in ("Feature Service", "Map Service"):
            roots.append({"url": data.get("url")})
        found = False
        examined = 0
        while roots and examined < 1000:
            item = roots.pop()
            examined += 1
            if not isinstance(item, dict):
                continue
            target = item.get("url")
            if isinstance(target, str) and RESOURCE.search(urlsplit(target).path):
                evidence = discovery.graph.proof(url, "arcgis_item_or_webmap", content_hash=content_hash)
                discovery.enqueue(target, depth + 1, "data", parent, "references_arcgis_service", evidence)
                found = True
            if isinstance(item.get("layers"), list):
                roots.extend(item["layers"][:1000])
        if roots:
            discovery.defer(url, "arcgis_webmap_layer_limit")
        return found
    base = urlunsplit(parts._replace(path=parts.path.rstrip("/"), query="", fragment=""))
    credentials = [(k, v) for k, v in parse_qsl(parts.query) if k.lower() in ("token", "apikey")]
    evidence = discovery.graph.proof(url, "arcgis_metadata", content_hash=content_hash)
    if is_layer(url) and isinstance(data.get("fields"), list):
        discovery.graph.nodes[parent].attributes.update(platform="arcgis", layer_name=data.get("name", ""))
        capabilities = data.get("capabilities", "")
        if capabilities and "query" not in {s.strip().lower() for s in capabilities.split(",")}:
            discovery.defer(url, "arcgis_layer_not_queryable")
            return True
        query = (
            base
            + "/query?"
            + urlencode(
                [
                    *credentials,
                    ("f", "json"),
                    ("where", "1=1"),
                    ("outFields", "*"),
                    ("resultRecordCount", "1"),
                    ("returnGeometry", "true"),
                ]
            )
        )
        discovery.add_api(Candidate(query), url, evidence, parent)
        if data.get("hasAttachments"):
            discovery.add_api(
                Candidate(base + "/queryAttachments?f=json&objectIds={objectIds}", unresolved=True),
                url,
                evidence,
                parent,
            )
        for relation in (data.get("relationships") or [])[:100]:
            related_id = relation.get("relatedTableId") if isinstance(relation, dict) else None
            if type(related_id) is int and related_id >= 0:
                rid = relation.get("id")
                if type(rid) is int and rid >= 0:
                    discovery.add_api(
                        Candidate(
                            base
                            + "/queryRelatedRecords?f=json&objectIds={objectIds}&relationshipId="
                            + str(rid)
                            + "&outFields=*",
                            unresolved=True,
                        ),
                        url,
                        evidence,
                        parent,
                    )
                target = (
                    base.rsplit("/", 1)[0]
                    + "/"
                    + str(related_id)
                    + "?"
                    + urlencode([*credentials, ("f", "json")])
                )
                discovery.enqueue(target, depth + 1, "data", parent, "related_arcgis_table", evidence)
        if len(data.get("relationships") or []) > 100:
            discovery.defer(url, "arcgis_relationship_list_limit")
        return True
    found = False
    for group in ("layers", "tables"):
        for layer in (data.get(group) or [])[:1000]:
            if isinstance(layer, dict) and type(layer.get("id")) is int and layer["id"] >= 0:
                target = base + "/" + str(layer["id"]) + "?" + urlencode([*credentials, ("f", "json")])
                discovery.enqueue(target, depth + 1, "data", parent, "contains_arcgis_layer", evidence)
                found = True
        if len(data.get(group) or []) > 1000:
            discovery.defer(url, "arcgis_layer_list_limit")
    return found
