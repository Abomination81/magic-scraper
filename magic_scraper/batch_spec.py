"""Explicit, bounded collection manifests and Tableau domain compilation."""

import hashlib
import itertools
import json
import math
import re
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from .harvest import HarvestOptions
from .models import Model
from .recipes import CollectionRecipe, canonical, recipe_identity
from .tableau_spec import TableauQuery, is_view
from .urls import safe_url

Scalar = str | int | float | bool


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def read_json(path, limit=50_000_000):
    path = Path(path).expanduser()
    with path.open("rb") as stream:
        raw = bytearray()
        while len(raw) <= limit:
            chunk = stream.read(min(65536, limit + 1 - len(raw)))
            if not chunk:
                break
            raw.extend(chunk)
    if len(raw) > limit:
        raise ValueError("Batch input exceeds byte limit")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate JSON object key in batch input")
            result[key] = value
        return result

    def constant(_):
        raise ValueError("Nonfinite JSON number in batch input")

    try:
        value = json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)
    except (UnicodeDecodeError, RecursionError):
        raise ValueError("Invalid encoding or excessive nesting in batch input") from None
    return value, hashlib.sha256(raw).hexdigest()


class BatchPartition(Model):
    recipe: CollectionRecipe
    selection: dict[str, Scalar] = Field(default_factory=dict, max_length=20)

    @property
    def id(self):
        return digest(recipe_identity(self.recipe))


class BatchManifest(Model):
    schema_version: Literal[1] = 1
    partitions: list[BatchPartition] = Field(min_length=1, max_length=10_000)
    identity_paths: list[str] = Field(default_factory=list, max_length=20)
    comparison_paths: list[str] = Field(default_factory=list, max_length=100)
    evidence: dict = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_manifest(self):
        if len({p.id for p in self.partitions}) != len(self.partitions):
            raise ValueError("Duplicate collection recipe in batch")
        for p in self.identity_paths + self.comparison_paths:
            if len(p) > 1000 or not p.startswith("/") or re.search(r"~(?![01])", p):
                raise ValueError("Batch field paths must be nonempty JSON Pointers")
        if len(canonical(self.model_dump()).encode()) > 50_000_000:
            raise ValueError("Batch manifest exceeds 50 MB")
        return self


class BatchOptions(Model):
    collection: HarvestOptions = Field(default_factory=HarvestOptions)
    max_partitions_per_run: int = Field(default=10, ge=1, le=10_000)
    max_requests: int = Field(default=10_000, ge=1, le=1_000_000)
    max_total_bytes: int = Field(default=1024**3, ge=1024, le=10 * 1024**4)
    max_seconds: float = Field(default=1800, ge=0.1, le=86400)
    max_records: int = Field(default=10_000_000, ge=1, le=1_000_000_000)
    max_output_bytes: int = Field(default=10 * 1024**3, ge=1, le=10 * 1024**4)


class BatchRequest(BatchOptions):
    manifest: BatchManifest


class TableauAxis(Model):
    kind: Literal["parameter", "filter"]
    name: str = Field(min_length=1, max_length=1000)
    values: list[Scalar] | None = Field(default=None, min_length=1, max_length=100_000)


class TableauBatchRequest(Model):
    recipe: CollectionRecipe
    inventory_file: str = Field(min_length=1, max_length=4000)
    axes: list[TableauAxis] = Field(min_length=1, max_length=10)
    max_partitions: int = Field(default=1000, ge=1, le=10_000)
    identity_paths: list[str] = Field(default_factory=list, max_length=20)
    comparison_paths: list[str] = Field(default_factory=list, max_length=100)


def native(cell):
    value = cell.get("native")
    if isinstance(value, dict) and set(value) == {"$tableauDate"}:
        value = value["$tableauDate"]
    if type(value) not in (str, int, float, bool) or isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Domain contains unsupported native values; select a supported explicit subset")
    return value


def compile_tableau_batch(request: TableauBatchRequest):
    try:
        return _compile_tableau_batch(request)
    except (KeyError, TypeError, IndexError, AttributeError):
        raise ValueError("Malformed Tableau inspection report") from None


def _compile_tableau_batch(request):
    report, source_hash = read_json(request.inventory_file)
    recipe = request.recipe
    if recipe.method != "GET" or recipe.adapter not in ("auto", "tableau") or not is_view(recipe.url):
        raise ValueError("Tableau batches require a published view recipe")
    if not isinstance(report, dict) or report.get("url") != safe_url(recipe.url) or "inventory" not in report:
        raise ValueError("Use inspect-tableau report.json for the same published URL")
    inventory = report["inventory"]
    selection = recipe.tableau or TableauQuery()
    sheet_name = selection.sheet or inventory.get("active")
    sheets = [s for s in inventory.get("sheets", []) if s["name"] == sheet_name]
    if len(sheets) != 1:
        raise ValueError("Selected published sheet was not inspected")
    worksheets = [
        w for w in sheets[0]["worksheets"] if not selection.worksheet or w["name"] == selection.worksheet
    ]
    if len(worksheets) != 1:
        raise ValueError("Select one inspected worksheet before partitioning")
    if len({(a.kind, a.name) for a in request.axes}) != len(request.axes):
        raise ValueError("Duplicate partition axis")
    choices, evidence = [], []
    for axis in request.axes:
        if axis.kind == "parameter":
            matches = [p for p in inventory.get("parameters", {}).get("value", []) if p["name"] == axis.name]
            if len(matches) != 1 or matches[0].get("allowableType") != "list":
                raise ValueError("A partition parameter needs an inspected finite list domain")
            item = matches[0]
            cells, count, truncated = item["allowable"], item["allowableCount"], item["truncated"]
        else:
            matches = [
                f for f in worksheets[0].get("filters", {}).get("value", []) if f["field"] == axis.name
            ]
            if len(matches) != 1 or matches[0].get("type") != "categorical":
                raise ValueError("A partition filter needs an inspected categorical domain")
            domain = matches[0].get("domain", {}).get("value")
            if domain is None:
                raise ValueError("Filter domain was unavailable during inspection")
            cells, count, truncated = domain["values"], domain["count"], domain["truncated"]
        if type(count) is not int or count < 0 or type(truncated) is not bool or not isinstance(cells, list):
            raise ValueError("Invalid inspected domain count or truncation marker")
        if len(cells) > count or not truncated and len(cells) != count:
            raise ValueError("Inspected domain count disagrees with saved values")
        if truncated and axis.values is None:
            raise ValueError(
                "Truncated domain cannot define a complete partition axis; inspect more values or choose an explicit subset"
            )
        supported = {}
        for cell in cells:
            try:
                value = native(cell)
            except ValueError:
                if axis.values is None:
                    raise
                continue
            if axis.kind == "filter" and not isinstance(value, str):
                if axis.values is None:
                    raise ValueError("Categorical partition filters currently require string native values")
                continue
            key = canonical(value)
            if key in supported:
                raise ValueError("Duplicate native choice in inspected domain")
            supported[key] = value
        selected = list(supported.values()) if axis.values is None else axis.values
        if not selected or len({canonical(v) for v in selected}) != len(selected):
            raise ValueError("Partition choices must be nonempty and unique")
        if any(canonical(v) not in supported for v in selected):
            raise ValueError("Partition choice not found among the inspected native values")
        choices.append(selected)
        evidence.append(
            {
                "kind": axis.kind,
                "name": axis.name,
                "observed_count": count,
                "saved_count": len(cells),
                "selected_count": len(selected),
                "source_truncated": truncated,
                "domain_sha256": digest(canonical(cells)),
            }
        )
    total = math.prod(len(c) for c in choices)
    if total > request.max_partitions:
        raise ValueError(
            f"Partition product {total} exceeds configured maximum {request.max_partitions}; choose subsets or raise the bound"
        )
    partitions = []
    for values in itertools.product(*choices):
        copy = recipe.model_dump()
        q = selection.model_dump()
        q.update(sheet=sheet_name, worksheet=worksheets[0]["name"])
        labels = {}
        for axis, value in zip(request.axes, values):
            labels[axis.kind + ":" + axis.name] = value
            if q.get("selection_order") and not any(
                step["kind"] == axis.kind and step["name"] == axis.name for step in q["selection_order"]
            ):
                q["selection_order"].append({"kind": axis.kind, "name": axis.name})
            if axis.kind == "parameter":
                q["parameters"][axis.name] = value
            else:
                q["filters"] = [f for f in q["filters"] if f["field"] != axis.name]
                q["filters"].append({"field": axis.name, "values": [value]})
        copy.update(adapter="tableau", tableau=q, expected_count=None)
        partitions.append(BatchPartition(recipe=CollectionRecipe.model_validate(copy), selection=labels))
    return BatchManifest(
        partitions=partitions,
        identity_paths=request.identity_paths,
        comparison_paths=request.comparison_paths,
        evidence={
            "kind": "tableau_inspected_domains",
            "url": report["url"],
            "inventory_file_sha256": source_hash,
            "observed_at": report.get("at"),
            "axes": evidence,
            "combinations": total,
            "meaning": "Cartesian product of selected observed choices; dependent-domain validity and source coverage must be checked per job",
        },
    )
