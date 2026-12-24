"""Read-only JSON document extraction evidence for projection and reconciliation."""

import time
from .batch_spec import digest
from .dataset_source import decode
from .file_source import source_identity
from .json_catalog import verify_catalogs
from .jsondoc_spec import JSONDocumentRequest
from .jsondoc_state import check_index, checkpoint_items
from .manifest_links import references
from .recipes import canonical


def policy(source):
    identity = source.meta("identity")
    if (
        not isinstance(identity, dict)
        or set(identity) != {"codec", "source_dir", "request"}
        or identity["codec"] != 1
    ):
        raise ValueError("JSON document extraction identity corrupt")
    return JSONDocumentRequest(
        source_dir=identity["source_dir"],
        **identity["request"],
        max_input_bytes=source.limits.max_input_bytes,
        max_record_bytes=min(source.limits.max_record_bytes, 100000000),
        max_item_bytes=min(source.limits.max_record_bytes, 20000000),
        max_token_bytes=min(source.limits.max_record_bytes, 20000000),
        max_depth=256,
        max_scope_keys=1000000,
        max_scope_key_bytes=200000000,
        max_scan_tokens=1000000000,
        max_tokens=10000000,
        max_batch_bytes=min(200000000, max(16000000, source.limits.max_record_bytes)),
        max_references_per_item=100000,
        max_references_per_batch=1000000,
        max_manifest_members=10000000,
        max_manifest_index_bytes=100 * 1024**3,
    )


def prepare_jsondocuments(source):
    report, db = source.report, source.db
    started = time.monotonic()

    def tick():
        if time.monotonic() - started > source.limits.max_validation_seconds:
            raise ValueError("JSON document source validation time bound exceeded")

    if source.meta("report") != report:
        raise ValueError("JSON document report disagrees with checkpoint")
    files, done, items, issues = db.execute(
        "SELECT count(*),sum(complete),sum(next_item),sum(issue!='') FROM streams"
    ).fetchone()
    records = db.execute("SELECT count(*) FROM items WHERE kind='json'").fetchone()[0]
    refs = dict(
        db.execute(
            "SELECT json_extract(j.value,'$.status'),count(*) FROM items l,json_each(l.body,'$.file_references') j GROUP BY 1"
        )
    )
    if (files, done, items, issues, records, refs) != (
        report["files"],
        report["completed_files"],
        report["items"],
        report["unresolved_files"],
        report["rows"],
        report["member_references"],
    ):
        raise ValueError("JSON document report counts disagree with checkpoint")
    if bool(report["accepted"]) != (files == done and not issues and not report["reason"]):
        raise ValueError("JSON document completion disagrees with checkpoint")
    req = policy(source)
    check_index(db, req, report["manifest_index"], tick)
    if source.meta("manifest_index") != report["manifest_index"]:
        raise ValueError("JSON document manifest index report changed")
    for key, body, seal in db.execute(
        "SELECT id,substr(CAST(body AS BLOB),1,?),seal FROM sources ORDER BY id",
        (req.max_metadata_bytes + 1,),
    ):
        tick()
        if len(body) > req.max_metadata_bytes:
            raise ValueError("JSON document source metadata exceeds bound")
        value = decode(body)
        if (
            value["id"] != key
            or source_identity(value) != seal
            or bool(db.execute("SELECT 1 FROM streams WHERE source=?", (key,)).fetchone())
            != value["selected"]
        ):
            raise ValueError("JSON document source seal or selection corrupt")
    source.additional_marks = []

    def bodies(table, order):
        for (body,) in db.execute(
            f"SELECT substr(CAST(body AS BLOB),1,?) FROM {table} ORDER BY {order}",
            (source.limits.max_record_bytes + 1,),
        ):
            if len(body) > source.limits.max_record_bytes:
                raise ValueError("JSON document checkpoint catalog record exceeds bound")
            yield decode(body)

    def streams():
        for k, n, c, i, raw, size in db.execute(
            "SELECT source,next_item,complete,issue,coalesce(substr(CAST(framing AS BLOB),1,?),x''),length(CAST(framing AS BLOB)) FROM streams ORDER BY source",
            (req.max_metadata_bytes + 1,),
        ):
            if size > req.max_metadata_bytes or len(raw) != size:
                raise ValueError("JSON document framing metadata exceeds bound")
            yield dict(source=k, items=n, complete=bool(c), issue=i, framing=decode(raw) if raw else None)

    catalogs = {
        "items": bodies("items", "source,ordinal"),
        "member_links": references(db, source.limits.max_record_bytes, table="items"),
        "sources": bodies("sources", "id"),
        "streams": streams(),
    }
    verify_catalogs(source, report, catalogs, tick, label="JSON document", records="items")
    source.expected_rows = records
    source.checkpoint = digest(canonical(source.meta("identity")) + report["artifacts"]["dataset"]["sha256"])
    source.adapter = "jsondocuments"
    source.evidence.update(
        completion=report["status"],
        coverage=report["coverage"],
        adapter="jsondocuments",
        source_scope=report["source_scope"],
        snapshot_consistency="verified_local_json_document_extraction",
        number_representation="exact_safe_integers_and_tagged_lexical_numbers; reserved_objects_escaped",
    )


def jsondocuments_rows(source):
    started = time.monotonic()

    def tick():
        if time.monotonic() - started > source.limits.max_validation_seconds:
            raise ValueError("JSON document row validation time bound exceeded")

    ordinal = 0
    for kind, hashed in checkpoint_items(source.db, policy(source), tick):
        if kind == "json":
            ordinal += 1
            yield None, ordinal, hashed
