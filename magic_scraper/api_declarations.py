"""Choose a declared interface reader without treating schemas as dataset rows."""

import json
import re

from .api_documents import DocumentError, read
from . import event_contracts, openapi_contracts
from .urls import safe_url
from .api_snapshot import sha


def inspect(discovery, data, url, parent, content_hash="", *, text=None, syntax="json"):
    return event_contracts.inspect(
        discovery, data, url, parent, content_hash, text=text, syntax=syntax
    ) or openapi_contracts.inspect(discovery, data, url, parent, content_hash, text=text, syntax=syntax)


def inspect_text(discovery, text, url, parent, content_hash="", *, syntax="json"):
    try:
        data = read(text, syntax) if syntax == "yaml" else json.loads(text)
    except (DocumentError, ValueError):
        for name, module in (("asyncapi", event_contracts), ("openapi", openapi_contracts)):
            pattern = r"(?m)^['\"]?" + name + r"['\"]?\s*:" if syntax == "yaml" else r'"' + name + r'"\s*:'
            if name in url.lower() or re.search(pattern, text):
                return module.inspect(
                    discovery, {}, url, parent, content_hash, text=text, syntax=syntax, suspected=True
                )
        if syntax == "yaml":
            discovery.warnings.append({"url": safe_url(url), "reason": "invalid_yaml_document"})
        return False
    return inspect(discovery, data, url, parent, content_hash, text=text, syntax=syntax)


def inspect_yaml(discovery, text, url, parent, content_hash=""):
    return inspect_text(discovery, text, url, parent, content_hash, syntax="yaml")


def inspect_json_text(discovery, text, url, parent, content_hash=""):
    return inspect_text(discovery, text, url, parent, content_hash)


def metadata_marker(discovery, text, url):
    identity, content = sha(url), sha(text)
    for node in discovery.graph.nodes.values():
        if node.kind not in {"event_contract", "openapi_contract"}:
            continue
        document = node.attributes[node.kind]
        if document["source_identity_sha256"] == identity and document["text_sha256"] == content:
            return {
                "asyncapi" if node.kind == "event_contract" else "openapi": document["version"] or "invalid",
                "info": {},
            }
    # A recognized declaration can exceed the graph budget before it is retained.
    return {"asyncapi": "unknown", "openapi": "unknown", "info": {}}
