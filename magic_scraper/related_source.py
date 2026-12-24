"""Validate a completed ArcGIS seed collection before following its declared relations."""

import hashlib
import re
import time
from types import SimpleNamespace
from urllib.parse import urlsplit
from filelock import FileLock
from .arcgis import integer
from .batch import no_symlink
from .batch_spec import digest
from .dataset_source import DatasetInput, DatasetSource
from .recipes import canonical
from .urls import normalize_url


def open_arcgis_seeds(request, stack):
    req = request
    limits = SimpleNamespace(
        max_input_bytes=req.max_source_bytes,
        max_record_bytes=req.max_record_bytes,
        max_validation_seconds=req.max_validation_seconds,
    )
    source = DatasetSource(DatasetInput(path=req.source_dir, kind="collection"), limits)
    stack.callback(source.close)
    no_symlink(source.lock_path)
    stack.enter_context(FileLock(source.lock_path, timeout=0))
    source.prepare()
    if source.adapter != "arcgis" or source.evidence["completion"] != "complete":
        raise ValueError("Relationship traversal requires a completed, reconciled ArcGIS collection")
    snapshot = source.snapshot()
    spec = source.meta("arcgis")
    layer = normalize_url(source.report["adapter"]["layer_url"]).rstrip("/")
    if not re.search(r"/(?:FeatureServer|MapServer)/\d+$", layer, re.I) or urlsplit(layer).query:
        raise ValueError("Relationship traversal requires a FeatureServer or MapServer layer")
    from .arcgis_spec import source_parameters

    params = source_parameters(source)
    if spec.get("historic_moment") is not None or params.get("historicmoment") or params.get("gdbversion"):
        raise ValueError("Historical/versioned relationship reads need a separate supported contract")
    if any("[REDACTED]" in v for v in params.values()):
        raise ValueError(
            "Source uses redacted query credentials; use a profile-authenticated source collection"
        )
    verify_inventory(source, snapshot, spec, req.max_validation_seconds)
    return source, snapshot, spec, layer


def verify_inventory(
    source: DatasetSource, snapshot: dict, spec: dict, max_validation_seconds: float
) -> None:
    # Both inventories and the selected exported records must describe exactly the same OIDs.
    hashed, count, started = hashlib.sha256(), 0, time.monotonic()
    for oid, key in source.db.execute(
        "SELECT oid,record_key FROM arcgis_ids WHERE phase='initial' ORDER BY oid"
    ):
        integer(oid)
        if (
            key != digest(canonical([oid]))
            or not source.db.execute("SELECT 1 FROM records WHERE key=?", (key,)).fetchone()
        ):
            raise ValueError("ArcGIS source ID membership disagrees with collected records")
        hashed.update((str(oid) + "\n").encode())
        count += 1
        if time.monotonic() - started > max_validation_seconds:
            raise ValueError("Source ID validation exceeds max_validation_seconds")
    if count != snapshot["rows"] or count != spec["total"] or hashed.hexdigest() != spec["initial_id_hash"]:
        raise ValueError("ArcGIS source ID inventory hash/count changed")
    for a, b in (("initial", "verify"), ("verify", "initial")):
        if source.db.execute(
            "SELECT oid FROM arcgis_ids WHERE phase=? EXCEPT SELECT oid FROM arcgis_ids WHERE phase=? LIMIT 1",
            (a, b),
        ).fetchone():
            raise ValueError("ArcGIS source ID inventories disagree")
