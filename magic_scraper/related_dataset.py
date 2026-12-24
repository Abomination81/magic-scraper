"""Read-only relationship graph validation for managed dataset reconciliation."""

import time

from .batch_spec import digest
from .dataset_source import decode
from .recipes import canonical
from .related_spec import RelatedRequest
from .related_validation import node_record, validate_graph


def prepare_relations(source):
    started = time.monotonic()

    def tick():
        if time.monotonic() - started > source.limits.max_validation_seconds:
            raise ValueError("Relationship validation time bound exceeded")

    report, contract = source.report, source.meta("contract")
    if source.meta("report") != report:
        raise ValueError("Relationship report disagrees with checkpoint")
    limits = RelatedRequest(
        source_dir=contract["source"]["path"],
        depth=contract["depth"],
        max_nodes=100_000_000,
        max_edges=100_000_000,
        max_ranges=10_000_000,
        max_layers=10_000,
        max_record_bytes=source.limits.max_record_bytes,
        max_output_bytes=source.limits.max_input_bytes,
    )
    counts = validate_graph(source.db, contract, limits, tick)
    if any(report[k] != v for k, v in counts.items()):
        raise ValueError("Relationship report counts disagree with checkpoint")
    phase = source.meta("phase")
    complete = phase == "complete" and not report["reason"]
    if (
        complete != report["accepted"]
        or complete != (report["status"] == "complete")
        or phase != report["phase"]
    ):
        raise ValueError("Relationship completion disagrees with checkpoint")
    source.expected_rows = counts["records"]
    source.adapter = "arcgis_related"
    source.checkpoint = digest(canonical([contract, report["artifacts"]["dataset"]["sha256"], counts, phase]))
    source.evidence.update(
        completion=report["status"],
        coverage=report["coverage"],
        adapter=source.adapter,
        snapshot_consistency=report["snapshot_consistency"],
        depth=contract["depth"],
        depth_boundary_nodes=counts["depth_boundary_nodes"],
    )


def relation_rows(source):
    for ordinal, (layer, oid, depth, context, raw) in enumerate(
        source.db.execute(
            "SELECT layer,oid,depth,context,body FROM nodes WHERE body IS NOT NULL ORDER BY layer,oid"
        ),
        1,
    ):
        yield None, ordinal, digest(canonical(node_record(layer, oid, depth, decode(context), decode(raw))))
