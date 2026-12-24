"""Observed ArcGIS metadata to associated jobs, sharing the acquisition budget and lineage."""

from contextlib import ExitStack
from types import SimpleNamespace
from typing import Literal

from pydantic import Field, model_serializer
from filelock import FileLock

from .arcgis_spec import source_parameters
from .attachments import AttachmentRequest
from .attachment_bulk_spec import AttachmentInventoryOptions, omit_inventory_defaults
from .attachment_graph import AttachmentGraph
from .dataset_source import DatasetInput, DatasetSource, decode
from .related_source import open_arcgis_seeds
from .related_spec import RelatedRequest
from .recipes import CollectionRecipe
from .session_repair import matches_probe
from .sessions import PrepareSessionRequest


class AcquisitionArcGISPolicy(AttachmentInventoryOptions):
    attachments: bool = True
    relationships: bool = True
    related_attachments: bool = False
    depth: int = Field(default=2, ge=1, le=25)
    token_transport: Literal["header", "query"] = "header"
    max_features_per_run: int = Field(default=1000, ge=1, le=1_000_000)
    max_attachments_per_feature: int = Field(default=10_000, ge=1, le=1_000_000)
    max_nodes_per_run: int = Field(default=1000, ge=1, le=1_000_000)
    max_nodes: int = Field(default=1_000_000, ge=1, le=100_000_000)
    max_edges: int = Field(default=5_000_000, ge=1, le=100_000_000)
    max_ranges: int = Field(default=1_000_000, ge=1, le=10_000_000)
    max_layers: int = Field(default=1000, ge=1, le=10_000)
    max_relations_per_layer: int = Field(default=1000, ge=1, le=10_000)
    session_repairs: list[PrepareSessionRequest] = Field(default_factory=list, max_length=30)
    max_session_repairs: int = Field(default=1, ge=0, le=3)

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        if not self.related_attachments:
            value.pop("related_attachments", None)
        return omit_inventory_defaults(value, self)


def enqueue_associated(a, job, result):
    policy = a.request.arcgis
    if (
        policy is None
        or result.get("status") != "complete"
        or result.get("adapter", {}).get("name") != "arcgis"
    ):
        return
    directory = a.job_directory(job)
    with ExitStack() as stack:
        try:
            source, snapshot, spec, layer = open_arcgis_seeds(
                RelatedRequest(source_dir=str(directory)), stack
            )
        except ValueError as exc:
            if "Historical/versioned" not in str(exc):
                raise
            a.issue(job["id"], "associated_versioned_source_requires_separate_contract", {"job": job["id"]})
            return
        metadata = source.meta("arcgis_layer")
        params = source_parameters(source)
        if (
            spec.get("historic_moment") is not None
            or params.get("historicmoment")
            or params.get("gdbversion")
        ):
            a.issue(job["id"], "associated_versioned_source_requires_separate_contract", {"job": job["id"]})
            return
        selection = {
            "source": job["id"],
            "source_sha256": snapshot["sha256"],
            "inventory_sha256": spec["initial_id_hash"],
        }
        evidence = {**selection, "layer": layer}
        if (
            policy.attachments
            and a.request.download_files
            and metadata.get("hasAttachments") is True
            and "/FeatureServer/" in layer
        ):
            a.enqueue("attachments", selection, evidence, job["id"])
        if (
            policy.relationships
            and isinstance(metadata.get("relationships"), list)
            and metadata["relationships"]
        ):
            a.enqueue("related", selection, evidence, job["id"])


def associated_request(a, job):
    policy = a.request.arcgis
    if policy is None:
        raise ValueError("Associated jobs require their original ArcGIS acquisition policy")
    parent = a.store.read("job", job["parent"])
    graph_source = job["spec"].get("source_kind") == "relations"
    if (
        not parent
        or parent["kind"] != ("related" if graph_source else "api")
        or parent["status"] != "complete"
    ):
        raise ValueError("Associated job needs an accepted source collection")
    root = a.store.read("job", parent["parent"]) if graph_source else parent
    if not root or root["kind"] != "api" or root["status"] != "complete":
        raise ValueError("Graph attachment job needs its original accepted API collection")
    source_dir = str(a.job_directory(parent))
    cls = AttachmentRequest if job["kind"] == "attachments" else RelatedRequest
    defaults = cls(source_dir=source_dir)
    values = a.options(defaults)
    if job["kind"] == "attachments":
        values.update(a.options(a.request.downloads))
    values.update({k: v for k, v in policy.model_dump().items() if k in cls.model_fields})
    values["source_dir"] = source_dir
    if graph_source:
        values.update(source_kind="relations", layer_url=job["spec"]["layer_url"])
    if job["kind"] == "related" and policy.related_attachments:
        values["capture_attachment_metadata"] = True
    repairs = list(policy.session_repairs)
    if a.request.harvest.session_repair is not None and a.request.harvest.session_repair not in repairs:
        repairs.append(a.request.harvest.session_repair)
    recipe = CollectionRecipe.model_validate(root["spec"])
    matching = [r for r in repairs if matches_probe(recipe, r, str(a.directory / "requests"))]
    if len(matching) > 1:
        raise ValueError("Multiple session repairs match this ArcGIS source; select one workflow")
    if matching:
        values["session_repair"] = matching[0]
    request = cls.model_validate(values)
    with ExitStack() as stack:
        if graph_source:
            graph = AttachmentGraph(request, stack)
            if (graph.snapshot["sha256"], graph.snapshot["checkpoint"]) != (
                job["spec"]["source_sha256"],
                job["spec"]["graph_checkpoint"],
            ):
                raise ValueError("Graph attachment source differs from its observed handoff")
        else:
            _, snapshot, spec, _ = open_arcgis_seeds(request, stack)
            if (snapshot["sha256"], spec["initial_id_hash"]) != (
                job["spec"]["source_sha256"],
                job["spec"]["inventory_sha256"],
            ):
                raise ValueError("Associated job source differs from its observed handoff")
    return request


def enqueue_graph_attachments(a, job, result):
    policy = a.request.arcgis
    if (
        policy is None
        or not policy.related_attachments
        or not a.request.download_files
        or not result.get("accepted")
    ):
        return
    limits = SimpleNamespace(
        max_input_bytes=20 * 1024**3,
        max_record_bytes=a.request.max_record_bytes,
        max_validation_seconds=a.request.max_validation_seconds,
    )
    with ExitStack() as stack:
        source = DatasetSource(DatasetInput(path=str(a.job_directory(job)), kind="relations"), limits)
        stack.callback(source.close)
        stack.enter_context(FileLock(source.lock_path, timeout=0))
        source.prepare()
        snapshot = source.snapshot()
        if not source.meta("contract").get("capture_attachment_metadata"):
            raise ValueError("Automatic graph attachments require captured attachment metadata")
        for layer, raw in source.db.execute("SELECT url,body FROM layers WHERE verified=1 ORDER BY url"):
            spec = decode(raw)
            if not source.db.execute(
                "SELECT 1 FROM nodes WHERE layer=? AND depth>0 AND body IS NOT NULL LIMIT 1", (layer,)
            ).fetchone():
                continue
            available = spec["attachments"]["available"]
            if available is None:
                a.issue(
                    job["id"] + ":" + layer,
                    "related_layer_attachment_capability_unknown",
                    {"job": job["id"], "layer": layer},
                )
                continue
            if not available:
                continue
            selection = dict(
                source=job["id"],
                source_kind="relations",
                layer_url=layer,
                source_sha256=snapshot["sha256"],
                graph_checkpoint=snapshot["checkpoint"],
            )
            a.enqueue("attachments", selection, {**selection, "root_collection": job["parent"]}, job["id"])
