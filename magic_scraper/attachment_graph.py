"""Validate graph-node attachment authority against a completed graph and its root collection."""

import hashlib
import time
from pathlib import Path
from types import SimpleNamespace

from filelock import FileLock

from .arcgis_access import GraphAttachmentScope, collected_source
from .batch import no_symlink
from .batch_spec import digest
from .dataset_source import DatasetInput, DatasetSource, decode, file_mark
from .recipes import canonical
from .related_source import open_arcgis_seeds
from .urls import normalize_url


def edge_rows(db, layer=None, oid=None):
    query = "SELECT s.layer,s.oid,s.rid,e.target_layer,e.target_oid,e.hash,e.verified FROM edges e JOIN scans s ON s.id=e.scan"
    params = ()
    if layer is not None:
        query += " WHERE e.target_layer=? AND e.target_oid=?"
        params = (layer, oid)
    for source, parent, rid, target, child, hashed, verified in db.execute(
        query + " ORDER BY s.layer,s.oid,s.rid,e.target_oid", params
    ):
        yield dict(
            source_layer=source,
            source_object_id=parent,
            relationship_id=rid,
            target_layer=target,
            target_object_id=child,
            record_sha256=hashed,
            verified=bool(verified),
        )


def layer_rows(db):
    for url, raw, hashed, verified in db.execute("SELECT url,body,hash,verified FROM layers ORDER BY url"):
        yield dict(url=url, metadata=decode(raw), sha256=hashed, verified=bool(verified))


def validate_catalog(source, name, values, tick):
    path = source.path / (name + ".jsonl")
    no_symlink(path)
    before = file_mark(path)
    expected = source.report["artifacts"][name]
    hashed, size, count = hashlib.sha256(), 0, 0
    with path.open("rb") as stream:
        for value in values:
            tick()
            raw = (canonical(value) + "\n").encode()
            if len(raw) > source.limits.max_record_bytes or stream.read(len(raw)) != raw:
                raise ValueError("Graph association catalog differs from its checkpoint")
            hashed.update(raw)
            size += len(raw)
            count += 1
            if size > source.limits.max_input_bytes:
                raise ValueError("Graph association catalog exceeds the source bound")
        if stream.read(1) or (size, count, hashed.hexdigest()) != (
            expected["bytes"],
            expected["rows"],
            expected["sha256"],
        ):
            raise ValueError("Graph association catalog is incomplete or changed")
    if file_mark(path) != before:
        raise ValueError("Graph association catalog changed during validation")
    source.additional_marks = [*getattr(source, "additional_marks", []), (path, before)]
    return expected["sha256"]


class AttachmentGraph:
    def __init__(self, request, stack):
        started = time.monotonic()

        def tick():
            if time.monotonic() - started > request.max_validation_seconds:
                raise ValueError("Graph attachment source validation time bound exceeded")

        limits = SimpleNamespace(
            max_input_bytes=request.max_source_bytes,
            max_record_bytes=request.max_record_bytes,
            max_validation_seconds=request.max_validation_seconds,
        )
        self.source = source = DatasetSource(DatasetInput(path=request.source_dir, kind="relations"), limits)
        stack.callback(source.close)
        no_symlink(source.lock_path)
        stack.enter_context(FileLock(source.lock_path, timeout=0))
        source.prepare()
        if source.evidence["completion"] != "complete":
            raise ValueError("Graph attachments require a completed, verified relationship graph")
        self.snapshot = source.snapshot()
        contract = source.meta("contract")
        if not contract.get("capture_attachment_metadata"):
            raise ValueError(
                "Graph lacks attachment metadata; collect a new graph with capture_attachment_metadata"
            )
        self.layer = normalize_url(request.layer_url)
        row = source.db.execute(
            "SELECT body FROM layers WHERE url=? AND verified=1", (self.layer,)
        ).fetchone()
        if not row:
            raise ValueError("Attachment layer is absent from the verified relationship graph")
        self.layer_spec = decode(row[0])
        if self.layer_spec["attachments"]["available"] is not True:
            raise ValueError("Related layer does not advertise attachment access")
        hashed, count = hashlib.sha256(), 0
        for oid, _ in self.features():
            tick()
            hashed.update((str(oid) + "\n").encode())
            count += 1
        if not count:
            raise ValueError("Attachment layer has no selected related nodes")
        self.spec = {"oid": self.layer_spec["oid"], "initial_id_hash": hashed.hexdigest(), "total": count}
        edges_hash = validate_catalog(source, "edges", edge_rows(source.db), tick)
        layers_hash = validate_catalog(source, "layers", layer_rows(source.db), tick)
        root_request = request.model_copy(update={"source_dir": str(Path(contract["source"]["path"]).parent)})
        root, root_snapshot, _, root_layer = open_arcgis_seeds(root_request, stack)
        if root_snapshot != contract["source"]:
            raise ValueError("Graph's original collection changed")
        self.native_source = collected_source(root, request)
        expected_native = self.native_source.model_dump() if self.native_source else None
        if contract.get("native_source") != expected_native:
            raise ValueError("Graph source credential authority differs from its original collection")
        self.scope = GraphAttachmentScope(
            root_layer=root_layer,
            layer=self.layer,
            graph_sha256=self.snapshot["sha256"],
            graph_checkpoint=self.snapshot["checkpoint"],
            edges_sha256=edges_hash,
            layers_sha256=layers_hash,
            selected_ids_sha256=self.spec["initial_id_hash"],
        )
        self.root_snapshot = root_snapshot
        source.check_stable()

    def features(self):
        for oid, hashed in self.source.db.execute(
            "SELECT oid,hash FROM nodes WHERE layer=? AND depth>0 AND body IS NOT NULL ORDER BY oid",
            (self.layer,),
        ):
            yield oid, digest(canonical([self.layer, oid, hashed]))

    def associations(self, oid):
        for edge in edge_rows(self.source.db, self.layer, oid):
            yield {"graph": self.scope.model_dump(), "edge": edge, "root_source": self.root_snapshot}
