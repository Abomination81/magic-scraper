"""Derive request-distinct API observations from an already validated event journal."""

import hashlib
import time

from .batch_spec import digest
from .models import ApiOperation
from .recipes import canonical
from .stream_catalog_spec import StreamObservation, StreamCatalogState
from .urls import digest as short_digest, safe_url

PROTOCOLS = {"sse", "websocket", "fetch_sse", "fetch_ndjson", "fetch_jsonlines"}
FIELD_LIMIT = 128
PATH_LIMIT = 512
VISIT_LIMIT = 10000
DEPTH_LIMIT = 6


def fields(value, found, populated, tick):
    """Walk original JSON shapes without copying tagged numeric/object projections."""
    visits, truncated = 0, False

    def walk(item, path, depth):
        nonlocal visits, truncated
        visits += 1
        if visits > VISIT_LIMIT or len(path) > PATH_LIMIT:
            truncated = True
            return
        if visits % 256 == 0:
            tick()
        number = isinstance(item, dict) and set(item) == {"$number"}
        if path:
            if path not in found and len(found) >= FIELD_LIMIT:
                truncated = True
            else:
                found.add(path)
                if (
                    number
                    or isinstance(item, (int, float))
                    or item is False
                    or item == 0
                    or (isinstance(item, str) and item.strip() and item != "[REDACTED]")
                    or isinstance(item, (dict, list))
                    and bool(item)
                    or item is True
                ):
                    populated.add(path)
        if number or not isinstance(item, (dict, list)):
            return
        if depth >= DEPTH_LIMIT:
            truncated |= bool(item)
            return
        pairs = (
            enumerate(item)
            if isinstance(item, list)
            else (item["$object"] if set(item) == {"$object"} else item.items())
        )
        for key, child in pairs:
            if visits >= VISIT_LIMIT:
                truncated = True
                break
            pointer = path + "/" + str(key).replace("~", "~0").replace("/", "~1")
            walk(child, pointer, depth + 1)

    walk(value, "", 0)
    return truncated


def project(store, source, capacity, *, entries=None):
    """Bounded per-connection reduction; callers validate the journal before entry."""
    if not 0 <= capacity <= 2000:
        raise ValueError("Stream catalog capacity outside bounds")
    entries = store.state["entries"] if entries is None else entries
    if not isinstance(entries, int) or not 0 <= entries <= store.state["entries"]:
        raise ValueError("Stream catalog journal prefix unavailable")
    context = digest(canonical(store.get("contract")))
    deadline = time.monotonic() + store.options.max_validation_seconds
    rows, omitted = {}, 0

    def tick():
        if time.monotonic() > deadline:
            raise ValueError("Stream catalog validation time bound exceeded")

    for event in store.rows():
        tick()
        if event["ordinal"] > entries:
            break
        key = event["connection"]
        if event["kind"] == "open":
            if event["protocol"] not in PROTOCOLS:
                continue
            if len(rows) >= capacity:
                omitted += 1
                continue
            method = event.get(
                "method",
                "GET"
                if event["protocol"] == "sse"
                else ("WEBSOCKET" if event["protocol"] == "websocket" else "UNKNOWN"),
            )
            info = StreamObservation(
                protocol=event["protocol"],
                connection=key,
                context_sha256=context,
                observation_sha256="0" * 64,
                method=method,
                first_ordinal=event["ordinal"],
                last_ordinal=event["ordinal"],
                request_identity=("url_and_body_hashes" if event.get("request_body_sha256") else "url_hash")
                if event.get("url_sha256")
                else "endpoint_only",
                **{
                    k: event[k]
                    for k in (
                        "url_sha256",
                        "request_body_sha256",
                        "status",
                        "target_id",
                        "frame_id",
                        "action_id",
                        "network_request_id",
                    )
                    if k in event
                },
            )
            rows[key] = dict(
                info=info, url=safe_url(event["url"]), fields=set(), populated=set(), hashed=hashlib.sha256()
            )
        if key not in rows:
            continue
        row, kind = rows[key], event["kind"]
        info = row["info"]
        row["hashed"].update(canonical([event["ordinal"], digest(canonical(event))]).encode())
        info.last_ordinal = event["ordinal"]
        if kind == "message":
            info.messages += 1
            info.payload_bytes += event["payload_bytes"]
            if "record" in event:
                info.json_values += 1
                info.field_summary_truncated |= fields(event["record"], row["fields"], row["populated"], tick)
            elif event.get("parse_status") == "blank_line_preserved":
                info.blank_lines += 1
            elif event["encoding"] == "base64":
                info.binary_messages += 1
            else:
                info.non_json_messages += 1
        elif kind == "sent":
            info.sent_messages += 1
        elif kind == "end":
            info.end_reason = event.get("reason", "")
            info.source_complete = event.get("source_complete")
            info.framing_failure = event.get("framing_failure", "")
            info.unframed_bytes = event.get("unframed_bytes")
            info.unfinished_event = event.get("unfinished_event")
            info.response_sha256 = event.get("response_sha256")
            info.response_bytes = event.get("response_bytes")
    result = {}
    for row in rows.values():
        info = row["info"]
        info.observation_sha256 = row["hashed"].hexdigest()
        info = StreamObservation.model_validate(info.model_dump())
        identity = digest(canonical(["browser_stream", 1, context, info.connection]))
        locator = "connection:" + identity
        proof = short_digest(
            "|".join((row["url"], "browser_stream_observation", locator, info.observation_sha256, ""))
        )
        result[identity] = ApiOperation(
            id=identity,
            url=row["url"],
            method=info.method,
            state="observed",
            response_kind="stream",
            sources=[safe_url(source)],
            evidence_ids=[proof],
            response_fields=sorted(row["fields"]),
            populated_fields=sorted(row["populated"]),
            record_count_observed=info.json_values,
            status_code=info.status,
            stream=info,
            reason="Observed stream JSON values, not unique dataset records; use saved event artifacts or the browser capture contract",
        )
    return result, omitted


def synchronize(explorer):
    store, discovery = explorer.events, explorer.discovery
    normal = {k: op for k, op in discovery.catalog.operations.items() if op.stream is None}
    capacity = max(0, discovery.request.max_operations - len(normal))
    operations, omitted = project(store, discovery.request.url, capacity)
    for op in operations.values():
        info = op.stream
        proof = discovery.graph.proof(
            op.url, "browser_stream_observation", "connection:" + op.id, content_hash=info.observation_sha256
        )
        assert op.evidence_ids == [proof]
        discovery.catalog.sync(op)
    discovery.catalog.operations = {**normal, **operations}
    explorer.stream_catalog_state = StreamCatalogState(
        entries=store.state["entries"],
        chain=store.state["chain"],
        capacity=capacity,
        omitted_connections=omitted,
    ).model_dump()
    if omitted:
        discovery.defer(discovery.request.url, "stream_catalog_operation_limit")


def validate(explorer):
    state = getattr(explorer, "stream_catalog_state", None)
    actual = {k: op for k, op in explorer.discovery.catalog.operations.items() if op.stream is not None}
    if state is None:
        if actual:
            raise ValueError("Stream catalog lacks its journal prefix")
        return
    state = StreamCatalogState.model_validate(state)
    store = explorer.events
    if (
        store is None
        or state.entries > store.state["entries"]
        or state.capacity > explorer.discovery.request.max_operations
    ):
        raise ValueError("Stream catalog source or bound changed")
    last = store.db.execute("SELECT chain FROM journal WHERE n=?", (state.entries,)).fetchone()
    if state.chain != (last[0] if last else ""):
        raise ValueError("Stream catalog journal anchor changed")
    expected, omitted = project(store, explorer.discovery.request.url, state.capacity, entries=state.entries)
    if omitted != state.omitted_connections or {k: op.model_dump() for k, op in expected.items()} != {
        k: op.model_dump() for k, op in actual.items()
    }:
        raise ValueError("Stream catalog differs from original journal")
    for op in actual.values():
        proof = explorer.discovery.graph.evidence.get(op.evidence_ids[0])
        if (
            proof is None
            or proof.content_hash != op.stream.observation_sha256
            or proof.locator != "connection:" + op.id
            or proof.method != "browser_stream_observation"
            or proof.source_url != op.url
        ):
            raise ValueError("Stream catalog source evidence changed")
        node = explorer.discovery.graph.nodes.get(short_digest("api|" + op.id))
        if (
            node is None
            or node.url != op.url
            or node.state != "observed"
            or node.attributes.get("operation_id") != op.id
            or node.attributes.get("fields") != op.populated_fields
            or node.attributes.get("stream_connection") != op.stream.connection
            or node.attributes.get("stream_protocol") != op.stream.protocol
        ):
            raise ValueError("Stream catalog graph projection changed")
