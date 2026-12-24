"""Sealed incremental SQLite snapshots of bounded browser exploration state."""

import hashlib
import time
from collections import deque
from heapq import heapify

from .batch_spec import digest
from .dataset_source import bounded_json, decode
from .file_batch import FileStore
from .models import ApiOperation, Edge, Evidence, Node
from .recipes import canonical
from .urls import clean


class CheckpointLimit(Exception):
    pass


GROUPS = {
    "state",
    "transition",
    "network",
    "deferred",
    "frontier",
    "action",
    "item",
    "node",
    "edge",
    "proof",
    "api",
    "observation",
    "discovery_deferred",
    "warning",
    "scalar",
    "replay_action",
    "capture",
    "browser_file",
    "native_response",
    "native_download",
    "native_retry",
    "browser_renewal",
    "event_state",
    "visual_asset",
}


def entries(e):
    yield from (("visual_asset", key, value) for key, value in e.visual_assets.items())
    if e.events:
        yield "event_state", "state", e.events.anchor()
    if e.renewal:
        yield "browser_renewal", "state", e.renewal.state
    for kind, values in (
        ("native_response", e.native_responses),
        ("native_download", e.native_download_events),
        ("native_retry", e.native_retries),
    ):
        yield from ((kind, key, value) for key, value in values.items())
    yield from (("browser_file", key, value) for key, value in e.browser_files.items())
    for kind, values in (("state", e.states), ("action", e.action_nodes), ("item", e.dom_items)):
        yield from ((kind, key, value) for key, value in values.items())
    yield from (("replay_action", key, e.replay_actions[key]) for key in e.action_nodes)
    for kind, values in (
        ("transition", e.transitions),
        ("network", e.network),
        ("deferred", e.deferred),
        ("observation", e.discovery.observations),
        ("discovery_deferred", e.discovery.deferred),
        ("warning", e.discovery.warnings),
    ):
        yield from ((kind, str(i), value) for i, value in enumerate(values))
    yield from (("frontier", item[3][-1]["id"], item) for item in e.frontier)
    for kind, values in (
        ("node", e.discovery.graph.nodes),
        ("proof", e.discovery.graph.evidence),
        ("api", e.discovery.catalog.operations),
        ("capture", e.discovery.captures),
    ):
        yield from ((kind, key, value.model_dump()) for key, value in values.items())
    yield from (
        ("edge", canonical(list(key)), value.model_dump()) for key, value in e.discovery.graph.edges.items()
    )
    d = e.discovery
    yield (
        "scalar",
        "state",
        {
            "sequence": e.sequence,
            "choices": sorted(e.choice_signatures),
            "queue": list(d.queue),
            "queued": sorted(d.queued),
            "visited": sorted(d.visited),
            "page_fields": {k: sorted(v) for k, v in d.page_fields.items()},
            "page_titles": d.page_titles,
            "raw_api_urls": d.raw_api_urls,
            "browser_targets": d.browser_targets,
            "browser_visited": sorted(d.browser_visited),
            "pages": d.pages,
            "assets": d.assets,
            "catalog_deferred": d.catalog.deferred,
            **({"capture_incomplete": True} if d.capture_incomplete else {}),
            "html_seen": sorted(e.html_seen),
            "engine": e.runtime.selected,
            "capabilities": e.runtime.notes,
            "static_done": e.static_done,
            "root_id": e.root_id,
            "access": d.transport.access.states,
            "profile_revision": d.transport.profile.data["revision"] if d.transport.profile else None,
            "totals": e.totals,
            **(
                {"stream_catalog": e.stream_catalog_state}
                if getattr(e, "stream_catalog_state", None) is not None
                else {}
            ),
        },
    )


def manifest(marks):
    seal = hashlib.sha256()
    for (kind, key), (hashed, size) in sorted(marks.items()):
        seal.update(canonical([kind, key, hashed, size]).encode())
    return seal.hexdigest()


class UICheckpoint(FileStore):
    def __init__(self, directory, request):
        super().__init__(directory, "ui")
        self.request = request
        self.marks = {}
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS entries(kind TEXT NOT NULL,key TEXT NOT NULL,body TEXT NOT NULL,hash TEXT NOT NULL,bytes INTEGER NOT NULL,PRIMARY KEY(kind,key))"
        )
        self.db.commit()

    def save(self, explorer):
        marks, total = {}, 0
        try:
            with self.db:
                for kind, key, value in entries(explorer):
                    raw = bounded_json(value, self.request.max_checkpoint_record_bytes)
                    size, hashed = len(raw.encode()), digest(raw)
                    total += size
                    if total > self.request.max_checkpoint_bytes:
                        raise CheckpointLimit("checkpoint_byte_budget")
                    if (kind, key) in marks:
                        raise ValueError("Duplicate UI checkpoint identity")
                    marks[kind, key] = hashed, size
                    if self.marks.get((kind, key)) != (hashed, size):
                        self.db.execute(
                            "INSERT OR REPLACE INTO entries VALUES (?,?,?,?,?)",
                            (kind, key, raw, hashed, size),
                        )
                self.db.executemany(
                    "DELETE FROM entries WHERE kind=? AND key=?", self.marks.keys() - marks.keys()
                )
                self.set("manifest", manifest(marks))
                self.set("bytes", total)
                self.set("generation", self.get("generation", 0) + 1)
        except ValueError as exc:
            if "exceeds max_record_bytes" in str(exc):
                raise CheckpointLimit("checkpoint_record_byte_budget") from exc
            raise
        self.marks = marks

    def load(self, e):
        if self.get("manifest") is None:
            if self.db.execute("SELECT 1 FROM entries LIMIT 1").fetchone():
                raise ValueError("UI checkpoint has unsealed entries")
            return False
        started, total, groups, marks = time.monotonic(), 0, {k: {} for k in GROUPS}, {}
        for kind, key, raw, hashed, size, actual_size in self.db.execute(
            "SELECT kind,key,substr(body,1,?),hash,bytes,length(CAST(body AS BLOB)) FROM entries ORDER BY kind,key",
            (self.request.max_checkpoint_record_bytes + 1,),
        ):
            if time.monotonic() - started > self.request.max_validation_seconds:
                raise ValueError("UI checkpoint validation time bound exceeded")
            total += actual_size
            if (
                total > self.request.max_checkpoint_bytes
                or actual_size > self.request.max_checkpoint_record_bytes
            ):
                raise ValueError("Saved UI checkpoint exceeds requested byte bounds")
            if kind not in GROUPS or size != actual_size or digest(raw) != hashed:
                raise ValueError("UI checkpoint entry corrupt")
            groups[kind][key] = decode(raw)
            marks[kind, key] = hashed, size
        if manifest(marks) != self.get("manifest") or total != self.get("bytes"):
            raise ValueError("UI checkpoint inventory seal corrupt")
        if set(groups["scalar"]) != {"state"}:
            raise ValueError("UI checkpoint state is missing")
        s = groups["scalar"]["state"]
        e.states, e.action_nodes, e.dom_items = groups["state"], groups["action"], groups["item"]
        e.replay_actions = groups["replay_action"]
        e.visual_assets = groups["visual_asset"]
        e.browser_files = groups["browser_file"]
        e.native_responses = groups["native_response"]
        e.native_download_events = groups["native_download"]
        e.native_retries = groups["native_retry"]
        if e.events:
            if set(groups["event_state"]) != {"state"}:
                raise ValueError("UI event capture state missing")
            e.events.verify_anchor(groups["event_state"]["state"])
        elif groups["event_state"]:
            raise ValueError("UI event capture policy changed")
        if e.renewal:
            if set(groups["browser_renewal"]) != {"state"}:
                raise ValueError("UI browser renewal state missing")
            e.renewal.state = groups["browser_renewal"]["state"]
        elif groups["browser_renewal"]:
            raise ValueError("UI browser renewal policy changed")
        for kind, owner, name in (
            ("transition", e, "transitions"),
            ("network", e, "network"),
            ("deferred", e, "deferred"),
            ("observation", e.discovery, "observations"),
            ("discovery_deferred", e.discovery, "deferred"),
            ("warning", e.discovery, "warnings"),
        ):
            values = groups[kind]
            if set(values) != {str(i) for i in range(len(values))}:
                raise ValueError("UI checkpoint event ordinal gap")
            setattr(owner, name, [values[str(i)] for i in range(len(values))])
        e.frontier = [tuple(value) for value in groups["frontier"].values()]
        heapify(e.frontier)
        d = e.discovery
        d.graph.nodes = {k: Node.model_validate(v) for k, v in groups["node"].items()}
        d.graph.evidence = {k: Evidence.model_validate(v) for k, v in groups["proof"].items()}
        d.graph.edges = {tuple(decode(k)): Edge.model_validate(v) for k, v in groups["edge"].items()}
        d.catalog.operations = {k: ApiOperation.model_validate(v) for k, v in groups["api"].items()}
        from .captures import ApiCapture

        d.captures = {k: ApiCapture.model_validate(v) for k, v in groups["capture"].items()}
        if any(k != v.id for k, v in d.captures.items()) or len(d.captures) > e.request.max_operations * 20:
            raise ValueError("UI capture identity or inventory bound changed")
        d.queue = deque(tuple(x) for x in s["queue"])
        d.queued, d.visited = {tuple(x) for x in s["queued"]}, {tuple(x) for x in s["visited"]}
        d.page_fields = {k: set(v) for k, v in s["page_fields"].items()}
        for name in ("page_titles", "raw_api_urls", "browser_targets", "pages", "assets"):
            setattr(d, name, s[name])
        d.browser_visited = set(s["browser_visited"])
        d.catalog.deferred = s["catalog_deferred"]
        d.capture_incomplete = s.get("capture_incomplete", False)
        e.sequence, e.choice_signatures = s["sequence"], set(s["choices"])
        e.html_seen = {tuple(x) for x in s["html_seen"]}
        e.runtime.selected, e.runtime.notes = s["engine"], s["capabilities"]
        e.static_done, e.root_id, e.totals = s["static_done"], s["root_id"], s["totals"]
        e.saved_access, e.saved_revision = s["access"], s["profile_revision"]
        e.stream_catalog_state = s.get("stream_catalog")
        self.marks = marks
        validate(e)
        return True


def validate(e):
    from .visual_capture import validate as validate_visual

    validate_visual(e)
    from .openapi_contracts import validate_graph as validate_openapi

    validate_openapi(e.discovery.graph)
    from .openapi_links import validate_node as validate_exchange, validate_bindings

    for node in e.discovery.graph.nodes.values():
        validate_exchange(node.model_dump(), e.discovery.request.requests_dir)
    graph = e.discovery.graph
    validate_bindings(
        list(graph.nodes.values()),
        lambda key: graph.nodes[key].model_dump() if key in graph.nodes else None,
        lambda key: graph.evidence[key].model_dump() if key in graph.evidence else None,
        lambda source, target, relation: graph.edges.get((source, target, relation)),
        e.discovery.request.requests_dir,
    )
    from .event_contracts import validate_graph

    validate_graph(e.discovery.graph)
    from .stream_catalog import validate as validate_stream_catalog

    validate_stream_catalog(e)
    from .explore import fingerprint
    from .urls import digest as ui_digest
    import json

    from .browser_files import validate_files

    validate_files(e)
    from .native_download_state import validate_native

    validate_native(e)
    if e.renewal:
        from .browser_repair_state import validate_renewal

        validate_renewal(e)

    if (
        len(e.states) > e.request.max_states
        or len(e.action_nodes) > e.request.max_branches
        or len(e.network) > e.request.max_network_events
    ):
        raise ValueError("Saved UI inventory exceeds requested bounds")
    graph = e.discovery.graph
    for capture in e.discovery.captures.values():
        if (
            capture.evidence_id not in graph.evidence
            or capture.operation.id not in e.discovery.catalog.operations
        ):
            raise ValueError("UI capture source evidence or operation is missing")
    for key, proof in graph.evidence.items():
        if proof.id != key:
            raise ValueError("UI evidence identity corrupt")
    for key, node in graph.nodes.items():
        if node.id != key or any(p not in graph.evidence for p in node.evidence_ids):
            raise ValueError("UI graph node/evidence corrupt")
    for key, edge in graph.edges.items():
        if (
            key != (edge.source, edge.target, edge.relation)
            or edge.source not in graph.nodes
            or edge.target not in graph.nodes
            or any(p not in graph.evidence for p in edge.evidence_ids)
        ):
            raise ValueError("UI graph edge/evidence corrupt")
    for key, state in e.states.items():
        if (
            state["id"] != key
            or fingerprint(state["frames"], state.get("targets")) != key
            or state["node_id"] not in graph.nodes
        ):
            raise ValueError("UI state fingerprint corrupt")
        from .ui_targets import validate_targets

        validate_targets(state, e.replay_actions)
        if (
            e.request.discover_popups != ("targets" in state)
            or len(state.get("targets", [])) > e.request.max_targets
        ):
            raise ValueError("UI target capture policy or bound changed")
        for action in state["path"]:
            if action["parent_state"] not in e.states or action["id"] not in e.action_nodes:
                raise ValueError("UI state replay path corrupt")
    if e.root_id and (e.root_id not in e.states or e.states[e.root_id]["path"]):
        raise ValueError("UI root state corrupt")
    for key, node_id in e.action_nodes.items():
        if node_id not in graph.nodes:
            raise ValueError("UI action node missing")
        action = e.replay_actions.get(key, {})
        if action.get("id") != key or action.get("parent_state") not in e.states:
            raise ValueError("UI action identity corrupt")
        if ui_digest(json.dumps({k: v for k, v in action.items() if k != "id"}, sort_keys=True)) != key:
            raise ValueError("UI action hash corrupt")
        if graph.nodes[node_id].attributes.get("action") != clean(action):
            raise ValueError("UI action differs from graph")
        if e.request.discover_popups:
            parent = e.states[action["parent_state"]]
            if action.get("target_id") not in {t["id"] for t in parent["targets"] if t["status"] == "open"}:
                raise ValueError("UI action target is missing or closed")
    seen = set()
    for priority, sequence, parent, path in e.frontier:
        if (
            priority not in (0, 1)
            or not 0 < sequence <= e.sequence
            or not path
            or parent not in e.states
            or path[-1]["parent_state"] != parent
        ):
            raise ValueError("UI frontier provenance corrupt")
        key = path[-1]["id"]
        if key in seen or key not in e.action_nodes or len(path) > e.request.max_action_depth:
            raise ValueError("UI frontier identity/depth corrupt")
        seen.add(key)
        for action in path:
            expected = e.replay_actions[action["id"]]
            if action != expected:
                raise ValueError("UI frontier action differs from graph")
    for transition in e.transitions:
        for key in transition.get("browser_file_ids", []):
            capture = e.browser_files.get(key, {})
            if not capture or capture.get("inspection", {}).get("eligible") is not False:
                raise ValueError("Browser failed transition lacks quarantined capture")
        if (
            transition["action_id"] not in e.action_nodes
            or transition["from_state"] not in e.states
            or transition["status"] not in ("observed", "failed", "budget_exhausted", "retry_wait")
        ):
            raise ValueError("UI transition provenance corrupt")
        if transition["status"] == "observed" and transition["to_state"] not in e.states:
            raise ValueError("UI transition target missing")
