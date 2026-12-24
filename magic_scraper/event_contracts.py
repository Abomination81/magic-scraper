"""Import, persist and export declared event interfaces with original text evidence."""

import json
import re
import base64
from pathlib import Path

from .api_documents import is_asyncapi, read, DocumentError
from .api_snapshot import ContractSnapshot, sha
from .asyncapi_spec import build
from .urls import clean, digest


def snapshots(nodes):
    for node in nodes:
        node = node.model_dump() if hasattr(node, "model_dump") else node
        if node["kind"] == "event_contract":
            yield ContractSnapshot.model_validate(node["attributes"]["event_contract"]).model_dump()


def catalog(nodes):
    return [
        {key: value for key, value in item.items() if key != "source_base64"} for item in snapshots(nodes)
    ]


def source_text(snapshot):
    try:
        raw = base64.b64decode(snapshot["source_base64"], validate=True)
        if base64.b64encode(raw).decode("ascii") != snapshot["source_base64"]:
            raise ValueError("Noncanonical event document encoding")
        text = raw.decode("utf-8")
    except (ValueError, UnicodeError) as exc:
        raise ValueError("Invalid retained event document encoding") from exc
    if sha(text) != snapshot["text_sha256"]:
        raise ValueError("Event contract source text changed")
    return text


def key(snapshot, entity=None):
    return snapshot["id"] if entity is None else snapshot["id"] + "|" + entity["pointer"]


def node_id(snapshot, entity=None):
    return digest(
        ("event_contract" if entity is None else "event_" + entity["kind"]) + "|" + key(snapshot, entity)
    )


def inspect(discovery, data, url, parent, content_hash="", *, text=None, syntax="json", suspected=False):
    if not suspected and not is_asyncapi(data):
        return False
    if text is None:
        try:
            text = json.dumps(data, ensure_ascii=False, allow_nan=False)
        except (ValueError, TypeError):
            discovery.defer(url, "invalid_event_contract_input")
            return True
    text_hash, identity = sha(text), sha(url)
    existing = list(snapshots(discovery.graph.nodes.values()))
    if any(
        item["source_identity_sha256"] == identity and item["text_sha256"] == text_hash for item in existing
    ):
        return True
    if len(discovery.graph.nodes) >= 10000:
        discovery.defer(url, "event_contract_graph_limit")
        return True
    used = sum(
        entity["kind"] == "operation"
        for node in discovery.graph.nodes.values()
        if node.kind in {"event_contract", "openapi_contract"}
        for entity in node.attributes.get(node.kind, {}).get("entities", [])
    )
    snapshot = build(
        text,
        syntax,
        url,
        max(0, discovery.request.max_operations - used),
        response_sha256=content_hash,
        max_entities=min(2000, 10000 - len(discovery.graph.nodes) - 1),
    )
    proof = discovery.graph.proof(url, "asyncapi_document", content_hash=text_hash)
    document = discovery.graph.node(
        "event_contract",
        url,
        key=key(snapshot),
        state="observed",
        label=snapshot["title"] or "AsyncAPI declaration",
        evidence=proof,
        event_contract=snapshot,
    )
    if parent:
        discovery.graph.link(parent, document, "declares_event_contract", proof)
    entity_ids = {}
    for entity in snapshot["entities"]:
        evidence = discovery.graph.proof(
            url, "asyncapi_declaration", entity["pointer"], content_hash=text_hash
        )
        label = (
            entity.get("channel_id") or entity.get("server_id") or entity.get("title") or entity["pointer"]
        )
        entity_ids[entity["pointer"]] = discovery.graph.node(
            "event_" + entity["kind"],
            url,
            key=key(snapshot, entity),
            label=str(label)[:300],
            evidence=evidence,
            contract_id=snapshot["id"],
            declaration=entity,
        )
        discovery.graph.link(document, entity_ids[entity["pointer"]], "declares_" + entity["kind"], evidence)
    for relation in snapshot["relations"]:
        discovery.graph.link(
            entity_ids[relation["source"]], entity_ids[relation["target"]], relation["relation"], proof
        )
    if snapshot["status"] != "declared":
        discovery.defer(url, "event_contract_" + snapshot["status"])
    return True


def inspect_yaml(discovery, text, url, parent, content_hash=""):
    try:
        data = read(text, "yaml")
    except DocumentError:
        if "asyncapi" not in url.lower() and not re.search(r"(?m)^['\"]?asyncapi['\"]?\s*:", text):
            discovery.warnings.append({"url": url, "reason": "invalid_yaml_document"})
            return False
        # A recognizable declaration is retained even when its decoding fails.
        return inspect(discovery, {}, url, parent, content_hash, text=text, syntax="yaml", suspected=True)
    return inspect(discovery, data, url, parent, content_hash, text=text, syntax="yaml")


def inspect_json_text(discovery, text, url, parent, content_hash=""):
    """Recognize malformed advertised declarations without manufacturing data rows."""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        if "asyncapi" not in url.lower() and not re.search(r'"asyncapi"\s*:', text):
            return False
        return inspect(discovery, {}, url, parent, content_hash, text=text, suspected=True)
    return inspect(discovery, data, url, parent, content_hash, text=text)


def validate_node(node, get_node, get_proof, get_edge):
    if node["kind"] != "event_contract":
        return
    snapshot = ContractSnapshot.model_validate(node["attributes"]["event_contract"]).model_dump()
    if (
        node["id"] != node_id(snapshot)
        or node["url"] != snapshot["source_url"]
        or node["state"] != "observed"
    ):
        raise ValueError("Event contract document identity changed")
    if snapshot["text_retained"]:
        text = source_text(snapshot)
        expected = build(
            text,
            snapshot["syntax"],
            snapshot["source_url"],
            snapshot["max_operations"],
            response_sha256=snapshot["response_sha256"],
            source_identity_sha256=snapshot["source_identity_sha256"],
            max_entities=snapshot["max_entities"],
        )
        if clean(expected) != snapshot:
            raise ValueError("Event contract projection differs from source")
    elif (
        snapshot["entities"]
        or snapshot["relations"]
        or snapshot["references"]
        or snapshot["source_base64"]
        or snapshot["status"] != "invalid"
    ):
        raise ValueError("Unretained event contract has fabricated declarations")
    proofs = [get_proof(p) for p in node["evidence_ids"]]
    if not any(
        p
        and p["method"] == "asyncapi_document"
        and p["content_hash"] == snapshot["text_sha256"]
        and p["source_url"] == snapshot["source_url"]
        for p in proofs
    ):
        raise ValueError("Event contract source evidence missing")
    ids = {}
    for entity in snapshot["entities"]:
        nid = node_id(snapshot, entity)
        child = get_node(nid)
        if (
            child is None
            or child["kind"] != "event_" + entity["kind"]
            or child["attributes"].get("contract_id") != snapshot["id"]
            or child["attributes"].get("declaration") != entity
            or child["url"] != snapshot["source_url"]
            or child["state"] != "candidate"
        ):
            raise ValueError("Event contract graph projection changed")
        if not any(
            p
            and p["method"] == "asyncapi_declaration"
            and p["locator"] == entity["pointer"]
            and p["content_hash"] == snapshot["text_sha256"]
            and p["source_url"] == snapshot["source_url"]
            for p in (get_proof(proof) for proof in child["evidence_ids"])
        ):
            raise ValueError("Event declaration evidence changed")
        if get_edge(node["id"], nid, "declares_" + entity["kind"]) is None:
            raise ValueError("Event contract declaration edge missing")
        ids[entity["pointer"]] = nid
    for relation in snapshot["relations"]:
        if get_edge(ids[relation["source"]], ids[relation["target"]], relation["relation"]) is None:
            raise ValueError("Event contract relationship edge missing")


def validate_graph(graph):
    for node in graph.nodes.values():
        if node.kind == "event_contract":
            validate_node(
                node.model_dump(),
                lambda key: graph.nodes[key].model_dump() if key in graph.nodes else None,
                lambda key: graph.evidence[key].model_dump() if key in graph.evidence else None,
                lambda source, target, relation: graph.edges.get((source, target, relation)),
            )


def export_sources(nodes, directory):
    """Rebuild missing decoded-text files only from retained, hash-checked snapshots."""
    from .artifacts import atomic_write
    from .batch import no_symlink
    from .downloads import hash_file

    artifacts = {}
    directory = Path(directory) / "event-documents"
    for snapshot in snapshots(nodes):
        if not snapshot["text_retained"]:
            continue
        text = source_text(snapshot)
        no_symlink(directory)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = directory / (snapshot["text_sha256"] + (".json" if snapshot["syntax"] == "json" else ".yaml"))
        no_symlink(path)
        if path.exists():
            if hash_file(path).hexdigest() != snapshot["text_sha256"]:
                raise ValueError("Saved event contract text artifact changed")
        else:
            atomic_write(path, text)
        artifacts["event_document_" + snapshot["text_sha256"]] = {
            "path": str(path.absolute()),
            "sha256": snapshot["text_sha256"],
            "bytes": path.stat().st_size,
        }
    return artifacts
