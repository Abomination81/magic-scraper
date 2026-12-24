"""Observed API summaries retain journal authority and do not grant API replay."""

import hashlib
from copy import deepcopy
from types import SimpleNamespace

import pytest

from magic_scraper.apis import ApiCatalog, Candidate
from magic_scraper.event_store import EventStore
from magic_scraper.event_spec import EventCaptureOptions
from magic_scraper.graph import SiteGraph
from magic_scraper.models import ApiOperation
from magic_scraper.recipes import compile_operation
from magic_scraper.stream_catalog import project, synchronize, validate, FIELD_LIMIT


def make(tmp_path, **contract):
    return EventStore(
        tmp_path, EventCaptureOptions(fetch_streams={"json_lines": {"blank_lines": "preserve"}}), contract
    )


def opened(store, key="first", body=b'{"filter":1}', protocol="fetch_jsonlines"):
    values = dict(
        connection=key,
        url="https://example.com/events",
        method="POST",
        status=200,
        url_sha256=hashlib.sha256(b"https://example.com/events").hexdigest(),
        request_body_sha256=hashlib.sha256(body).hexdigest(),
        target_id="popup",
        frame_id="frame",
        action_id="click",
        network_request_id=key,
    )
    if protocol.startswith("fetch_"):
        if protocol != "fetch_sse":
            fmt = protocol.removeprefix("fetch_")
            values.update(
                line_framing=store.options.fetch_streams.json_lines.framing(fmt),
                response_headers={
                    "content-type": "application/jsonl" if fmt == "jsonlines" else "application/x-ndjson"
                },
            )
        return store.streams.open(values)
    return store.append(dict(kind="open", protocol=protocol, **values))


def explorer(store, limit=100):
    graph = SiteGraph()
    discovery = SimpleNamespace(
        request=SimpleNamespace(url="https://example.com/page", max_operations=limit),
        graph=graph,
        catalog=ApiCatalog(graph, limit),
        deferred=[],
    )
    discovery.defer = lambda url, reason: discovery.deferred.append((url, reason))
    return SimpleNamespace(events=store, discovery=discovery, stream_catalog_state=None)


def reduce(store, capacity=100):
    store.validate()
    return project(store, "https://example.com/page", capacity)


def test_json_values_fields_eof_and_original_hash(tmp_path):
    with_store = make(tmp_path, profile_identity="profile-a")
    try:
        opened(with_store)
        raw = b'null\nfalse\n0\n\n{"id":2,"nested":{"zero":0,"no":false,"empty":null},"big":1e309,"$number":"literal"}'
        with_store.streams.feed("first", raw)
        with_store.streams.end("first", "response_ended")
        ops, omitted = reduce(with_store)
        (op,) = ops.values()
        assert not omitted and op.response_kind == "stream" and op.state == "observed"
        assert op.record_count_observed == 4 and op.stream.messages == 5 and op.stream.blank_lines == 1
        assert op.stream.json_values == 4 and op.stream.source_complete
        assert op.stream.response_sha256 == hashlib.sha256(raw).hexdigest()
        assert op.stream.target_id == "popup" and op.stream.request_identity == "url_and_body_hashes"
        assert {"/id", "/nested/zero", "/nested/no", "/big", "/$number"} <= set(op.populated_fields)
        assert "/nested/empty" in op.response_fields and "/nested/empty" not in op.populated_fields
        assert "/$object" not in op.response_fields
        with pytest.raises(ValueError, match="not a pagination recipe"):
            compile_operation(op, allow_read_post=True)
    finally:
        with_store.close()


@pytest.mark.parametrize("protocol", ["sse", "websocket", "fetch_sse", "fetch_ndjson"])
def test_transport_kinds_do_not_infer_remote_totals(tmp_path, protocol):
    store = make(tmp_path)
    try:
        opened(store, protocol=protocol)
        if protocol.startswith("fetch_"):
            raw = b'data: {"id":1}\n\ndata:plain\n\n' if protocol == "fetch_sse" else b'{"id":1}\n'
            store.streams.feed("first", raw)
            store.streams.end("first", "response_ended")
        else:
            store.append(
                dict(
                    kind="message",
                    connection="first",
                    protocol=protocol,
                    url="https://example.com/events",
                    payload='{"id":1}',
                )
            )
            store.append(
                dict(
                    kind="message",
                    connection="first",
                    protocol=protocol,
                    url="https://example.com/events",
                    payload="plain",
                )
            )
            store.append(
                dict(
                    kind="message",
                    connection="first",
                    protocol=protocol,
                    url="https://example.com/events",
                    payload=b"binary",
                )
            )
            store.append(
                dict(
                    kind="sent",
                    connection="first",
                    protocol=protocol,
                    url="https://example.com/events",
                    bytes=4,
                    sha256="a" * 64,
                )
            )
            store.append(
                dict(
                    kind="end",
                    connection="first",
                    protocol=protocol,
                    url="https://example.com/events",
                    reason="window_ended",
                )
            )
        (op,) = reduce(store)[0].values()
        assert op.stream.protocol == protocol and op.record_count_observed == 1
        assert (
            op.stream.remote_completeness == "not_established"
            and op.stream.replay == "saved_observation_only"
        )
        if not protocol.startswith("fetch_"):
            assert op.stream.sent_messages == op.stream.binary_messages == op.stream.non_json_messages == 1
            assert op.stream.source_complete is None
    finally:
        store.close()


@pytest.mark.parametrize("reason", ["window_ended", "response_failed", "process_interrupted"])
def test_interrupted_tail_does_not_become_catalog_record(tmp_path, reason):
    store = make(tmp_path)
    try:
        opened(store)
        store.streams.feed("first", b'{"id":1}\n{"hidden":2}')
        store.streams.end("first", reason)
        (op,) = reduce(store)[0].values()
        assert op.record_count_observed == 1 and op.response_fields == ["/id"]
        assert op.stream.end_reason == reason and not op.stream.source_complete
    finally:
        store.close()


def test_request_variants_and_reconnects_stay_separate(tmp_path):
    store = make(tmp_path)
    try:
        for key, body in [("a", b"one"), ("b", b"two"), ("reconnect", b"one")]:
            opened(store, key, body)
            store.streams.feed(key, b'{"id":1}\n')
            store.streams.end(key, "response_ended")
        ops, _ = reduce(store)
        assert len(ops) == 3 and {op.record_count_observed for op in ops.values()} == {1}
        assert len({op.stream.request_body_sha256 for op in ops.values()}) == 2
        assert len({op.id for op in ops.values()}) == 3
    finally:
        store.close()


def test_profile_context_is_part_of_stream_identity(tmp_path):
    identities = []
    for name in ("a", "b"):
        path = tmp_path / name
        path.mkdir()
        store = make(path, profile_identity=name)
        try:
            opened(store)
            identities.append(next(iter(reduce(store)[0])))
        finally:
            store.close()
    assert identities[0] != identities[1]


def test_malformed_tail_retains_prior_json_and_framing_failure(tmp_path):
    store = make(tmp_path)
    try:
        opened(store)
        assert store.streams.feed("first", b'{"id":1}\nnot-json\n')
        store.streams.end("first", "capture_limit")
        (op,) = reduce(store)[0].values()
        assert op.record_count_observed == 1 and op.stream.framing_failure == "malformed_json_line"
        assert op.stream.source_complete is False
    finally:
        store.close()


def test_catalog_sync_is_idempotent_and_keeps_static_and_normal_ops(tmp_path):
    store = make(tmp_path)
    try:
        opened(store)
        store.streams.feed("first", b'{"id":1}\n')
        store.streams.end("first", "response_ended")
        e = explorer(store)
        proof = e.discovery.graph.proof("https://example.com/events", "fixture")
        normal = e.discovery.catalog.add(
            Candidate("https://example.com/events", "GET"), "https://example.com/page", proof
        )
        e.discovery.catalog.observe(normal, [{"ordinary": 1}], 200, proof)
        before = normal.model_dump()
        synchronize(e)
        first = {k: op.model_dump() for k, op in e.discovery.catalog.operations.items()}
        synchronize(e)
        validate(e)
        assert first == {k: op.model_dump() for k, op in e.discovery.catalog.operations.items()}
        assert e.discovery.catalog.operations[normal.id].model_dump() == before
        assert len(first) == 2 and "stream" not in before
        assert compile_operation(normal).method == "GET"
    finally:
        store.close()


@pytest.mark.parametrize("field", ["count", "fields", "hash", "anchor", "missing", "proof"])
def test_catalog_corruption_rejected_against_original_journal(tmp_path, field):
    store = make(tmp_path)
    try:
        opened(store)
        store.streams.feed("first", b'{"id":1}\n')
        store.streams.end("first", "response_ended")
        e = explorer(store)
        synchronize(e)
        (op,) = e.discovery.catalog.operations.values()
        if field == "count":
            op.record_count_observed += 1
        elif field == "fields":
            op.response_fields.append("invented")
        elif field == "hash":
            op.stream.observation_sha256 = "a" * 64
        elif field == "anchor":
            e.stream_catalog_state["chain"] = "a" * 64
        elif field == "missing":
            e.discovery.catalog.operations.clear()
        else:
            e.discovery.graph.evidence[op.evidence_ids[0]].content_hash = "a" * 64
        with pytest.raises(ValueError, match="Stream catalog"):
            validate(e)
    finally:
        store.close()


def test_old_catalog_prefix_survives_committed_new_journal_suffix(tmp_path):
    store = make(tmp_path)
    try:
        opened(store)
        store.streams.feed("first", b'{"id":1}\n')
        e = explorer(store)
        synchronize(e)
        before = deepcopy(e.stream_catalog_state)
        store.streams.feed("first", b'{"id":2}\n')
        store.streams.end("first", "response_ended")
        validate(e)
        assert e.stream_catalog_state == before
        synchronize(e)
        validate(e)
        (op,) = e.discovery.catalog.operations.values()
        assert op.record_count_observed == 2
    finally:
        store.close()


def test_field_and_operation_limits_are_explicit(tmp_path):
    import json

    store = make(tmp_path)
    try:
        for key in ("a", "b"):
            opened(store, key)
            store.streams.feed(
                key, (json.dumps({f"field-{i}": i for i in range(FIELD_LIMIT + 5)}) + "\n").encode()
            )
            store.streams.end(key, "response_ended")
        e = explorer(store, 1)
        synchronize(e)
        validate(e)
        (op,) = e.discovery.catalog.operations.values()
        assert len(op.response_fields) == FIELD_LIMIT and op.stream.field_summary_truncated
        assert e.stream_catalog_state["omitted_connections"] == 1
        assert e.discovery.deferred[-1][1] == "stream_catalog_operation_limit"
    finally:
        store.close()


def test_absent_descriptor_preserves_legacy_operation_serialization():
    op = ApiOperation(id="old", url="https://example.com/api")
    assert "stream" not in op.model_dump()
    assert ApiOperation.model_validate(op.model_dump()).model_dump() == op.model_dump()
    with pytest.raises(ValueError, match="descriptor"):
        ApiOperation(id="bad", url=op.url, response_kind="stream")


def test_frontier_import_does_not_schedule_stream_observation(tmp_path):
    import json
    from magic_scraper.frontier_spec import ResourceImport, FrontierRequest, imported_items

    folder = tmp_path / "events"
    folder.mkdir()
    store = make(folder)
    try:
        opened(store)
        store.streams.feed("first", b'{"id":1}\n')
        store.streams.end("first", "response_ended")
        e = explorer(store)
        synchronize(e)
        (op,) = e.discovery.catalog.operations.values()
        # Distinct normal GET operation at the same URL remains discoverable.
        proof = e.discovery.graph.proof(op.url, "normal")
        normal = e.discovery.catalog.add(Candidate(op.url), "https://example.com/page", proof)
        data = {"api_catalog": [op.model_dump(), normal.model_dump()], "graph": e.discovery.graph.export()}
        path = tmp_path / "report.json"
        path.write_text(json.dumps(data))
        imported = list(
            imported_items(
                ResourceImport(path=str(path), kind="discovery"), FrontierRequest(url="https://example.com")
            )
        )
        assert len(imported) == 1 and imported[0].provenance["node"] != next(
            n["id"] for n in data["graph"]["nodes"] if n["attributes"].get("stream_connection")
        )
    finally:
        store.close()


def test_frontier_keeps_exact_newer_stream_prefix(tmp_path):
    from magic_scraper.frontier_spec import FrontierRequest
    from magic_scraper.frontier_store import FrontierStore

    path = tmp_path / "events"
    path.mkdir()
    store = make(path)
    target = tmp_path / "frontier"
    target.mkdir()
    frontier = FrontierStore(target, FrontierRequest(url="https://example.com"))
    try:
        opened(store)
        store.streams.feed("first", b'{"id":1}\n')
        e = explorer(store)
        synchronize(e)
        old = {
            "graph": e.discovery.graph.export(),
            "api_catalog": [op.model_dump() for op in e.discovery.catalog.operations.values()],
        }
        frontier.merge(old)
        store.streams.feed("first", b'{"id":2,"extra":true}\n')
        store.streams.end("first", "response_ended")
        synchronize(e)
        new = {
            "graph": e.discovery.graph.export(),
            "api_catalog": [op.model_dump() for op in e.discovery.catalog.operations.values()],
        }
        frontier.merge(new)
        frontier.merge(old)
        (op,) = new["api_catalog"]
        assert frontier.read("api", op["id"]) == op
        corrupt = deepcopy(new)
        corrupt["api_catalog"][0]["record_count_observed"] += 1
        with pytest.raises(ValueError, match="prefix changed"):
            frontier.merge(corrupt)
    finally:
        frontier.close()
        store.close()
