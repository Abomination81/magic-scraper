"""Read-only, locked dataset snapshots with byte and checkpoint-row verification."""

import hashlib
import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from .batch import no_symlink
from .batch_spec import BatchManifest, digest, read_json
from .models import Model
from .recipes import MISSING, canonical, pointer
from .tableau_spec import is_view


def valid_pointer(value):
    if len(value) > 2000 or value and not value.startswith("/") or re.search(r"~(?![01])", value):
        raise ValueError("Expected a JSON Pointer, including empty string for the whole record")
    return value


class DatasetInput(Model):
    path: str = Field(min_length=1, max_length=4000)
    kind: Literal[
        "auto",
        "collection",
        "batch",
        "extraction",
        "delimited",
        "jsonlines",
        "jsondocuments",
        "spreadsheet",
        "documents",
        "relations",
        "jsonl",
    ] = "auto"
    record_path: str | None = None
    fields: dict[str, str] = Field(default_factory=dict, max_length=100)
    allow_missing_fields: bool = False
    expected_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    expected_rows: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def validate_paths(self):
        self.path = str(Path(self.path).expanduser().absolute())
        if self.record_path is not None:
            valid_pointer(self.record_path)
        for name, path in self.fields.items():
            if not name or len(name) > 1000:
                raise ValueError("Projection field names must be nonempty and at most 1000 characters")
            valid_pointer(path)
        return self


def decode(raw):
    def pairs(items):
        obj = {}
        for k, v in items:
            if k in obj:
                raise ValueError("Duplicate JSON key in dataset record")
            obj[k] = v
        return obj

    def bad_constant(_):
        raise ValueError("Nonfinite JSON number in dataset record")

    try:
        return json.loads(raw, object_pairs_hook=pairs, parse_constant=bad_constant)
    except (UnicodeDecodeError, RecursionError, json.JSONDecodeError):
        raise ValueError("Malformed JSONL dataset record") from None


def bounded_json(value, limit):
    pieces, size = [], 0
    try:
        for piece in json.JSONEncoder(
            sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).iterencode(value):
            size += len(piece.encode())
            if size > limit:
                raise ValueError("Projected record exceeds max_record_bytes")
            pieces.append(piece)
    except RecursionError:
        raise ValueError("Excessively nested dataset record") from None
    return "".join(pieces)


def file_mark(path):
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


class DatasetSource:
    def __init__(self, spec, limits):
        self.spec, self.limits = spec, limits
        self.path = Path(spec.path)
        no_symlink(self.path)
        kind = spec.kind
        if kind == "auto":
            if self.path.is_file():
                kind = "jsonl"
            elif self.path.is_dir():
                candidates = [
                    k
                    for k, f in (
                        ("collection", "job.sqlite3"),
                        ("batch", "batch.sqlite3"),
                        ("extraction", "extract.sqlite3"),
                        ("delimited", "delimited.sqlite3"),
                        ("jsonlines", "jsonlines.sqlite3"),
                        ("jsondocuments", "jsondocuments.sqlite3"),
                        ("spreadsheet", "spreadsheet.sqlite3"),
                        ("documents", "documents.sqlite3"),
                        ("relations", "relations.sqlite3"),
                    )
                    if (self.path / f).exists()
                ]
                if len(candidates) != 1:
                    raise ValueError(
                        "Dataset directory must contain one recognized collection, batch, or extraction checkpoint"
                    )
                kind = candidates[0]
            else:
                raise ValueError("Dataset input does not exist")
        self.kind = kind
        self.file = self.path if kind == "jsonl" else self.path / "records.jsonl"
        no_symlink(self.file)
        if not self.file.is_file():
            raise ValueError("Dataset JSONL artifact is missing")
        if self.file.stat().st_size > limits.max_input_bytes:
            raise ValueError("Dataset input exceeds max_input_bytes")
        self.mark = file_mark(self.file)
        self.db = None
        self.adapter = None
        self.parts = []
        self.report = None
        self.evidence = {
            "kind": kind,
            "completion": "unknown",
            "coverage": "artifact_contents_only",
            "snapshot_consistency": "unverified",
        }

    @property
    def lock_path(self):
        return (
            None
            if self.kind == "jsonl"
            else self.path
            / (
                {
                    "collection": "job.lock",
                    "batch": "batch.lock",
                    "extraction": "extract.lock",
                    "delimited": "delimited.lock",
                    "jsonlines": "jsonlines.lock",
                    "jsondocuments": "jsondocuments.lock",
                    "spreadsheet": "spreadsheet.lock",
                    "documents": "documents.lock",
                    "relations": "relations.lock",
                }[self.kind]
            )
        )

    def prepare(self):
        if self.kind == "jsonl":
            return
        name = {
            "collection": "job",
            "batch": "batch",
            "extraction": "extract",
            "delimited": "delimited",
            "jsonlines": "jsonlines",
            "jsondocuments": "jsondocuments",
            "spreadsheet": "spreadsheet",
            "documents": "documents",
            "relations": "relations",
        }[self.kind]
        path = self.path / (name + ".sqlite3")
        for suffix in (".sqlite3", ".sqlite3-wal", ".sqlite3-shm", ".json"):
            no_symlink(self.path / (name + suffix))
        if path.stat().st_size > self.limits.max_input_bytes * 4:
            raise ValueError("Dataset checkpoint exceeds input-size bound")
        self.db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        self.db.execute("PRAGMA trusted_schema=OFF")
        self.db.execute("PRAGMA query_only=ON")
        self.db.execute("PRAGMA cache_size=-4096")
        self.db.execute("BEGIN")
        if (
            self.db.execute("PRAGMA quick_check").fetchone()[0] != "ok"
            or self.db.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ValueError("Dataset checkpoint integrity failed")
        report_path = self.path / (
            "report.json"
            if self.kind
            in (
                "extraction",
                "delimited",
                "jsonlines",
                "jsondocuments",
                "spreadsheet",
                "documents",
                "relations",
            )
            else name + ".json"
        )
        no_symlink(report_path)
        self.report = read_json(report_path)[0]
        if self.kind == "collection":
            state = self.meta("state")
            if not isinstance(state, dict):
                raise ValueError("Collection has no committed state")
            if state["status"] != self.report["status"] or state["row_count"] != self.report["records"]:
                raise ValueError("Collection report disagrees with checkpoint")
            self.expected_rows = state["row_count"]
            if self.db.execute("SELECT count(*),coalesce(sum(added),0) FROM pages").fetchone() != (
                state["page_count"],
                state["row_count"],
            ):
                raise ValueError("Collection page totals disagree with checkpoint")
            self.adapter = next(
                (k for k in ("tableau", "arcgis", "socrata") if self.meta(k) is not None), "generic"
            )
            adapter = self.meta(self.adapter) if self.adapter != "generic" else None
            if (
                state["status"] == "complete"
                and adapter
                and (not adapter.get("reconciled") or adapter.get("phase") != "complete")
            ):
                raise ValueError("Collection completion lacks adapter reconciliation marker")
            self.checkpoint = digest(canonical([state, adapter]))
            self.evidence.update(
                completion=state["status"],
                coverage=self.report["coverage"],
                recipe_hash=state["recipe_hash"],
                adapter=self.adapter,
                snapshot_consistency=self.report.get("snapshot_consistency", "unverified"),
            )
        elif self.kind == "extraction":
            from .parquet_source import prepare_extraction

            prepare_extraction(self)
        elif self.kind == "delimited":
            from .delimited_source import prepare_delimited

            prepare_delimited(self)
        elif self.kind == "jsondocuments":
            from .jsondoc_source import prepare_jsondocuments

            prepare_jsondocuments(self)
        elif self.kind == "jsonlines":
            from .jsonl_source import prepare_jsonlines

            prepare_jsonlines(self)
        elif self.kind == "spreadsheet":
            from .spreadsheet_source import prepare_spreadsheet

            prepare_spreadsheet(self)
        elif self.kind == "documents":
            from .document_source import prepare_documents

            prepare_documents(self)
        elif self.kind == "relations":
            from .related_dataset import prepare_relations

            prepare_relations(self)
        else:
            no_symlink(self.path / "manifest.json")
            manifest = BatchManifest.model_validate(read_json(self.path / "manifest.json")[0])
            rows = self.db.execute(
                "SELECT id,ordinal,status,records,dataset_hash,index_hash,result FROM partitions ORDER BY ordinal"
            ).fetchall()
            if [(p.id, i) for i, p in enumerate(manifest.partitions)] != [(r[0], r[1]) for r in rows]:
                raise ValueError("Batch manifest and checkpoint partition inventory disagree")
            self.parts = rows
            self.tableau_parts = {
                p.id
                for p in manifest.partitions
                if p.recipe.adapter == "tableau" or p.recipe.adapter == "auto" and is_view(p.recipe.url)
            }
            complete = all(r[2] == "complete" for r in rows)
            if complete != (self.report["status"] == "complete"):
                raise ValueError("Batch report disagrees with checkpoint completion")
            if any(r[2] == "complete" and (not r[4] or not r[5]) for r in rows):
                raise ValueError("Batch partition lacks sealed dataset/index hashes")
            self.expected_rows = sum(r[3] for r in rows if r[4])
            self.checkpoint = digest(canonical([self.meta("identity"), manifest.model_dump(), rows]))
            self.evidence.update(
                completion="complete" if complete else "partial",
                coverage="completed_child_artifacts",
                partitions=len(rows),
                completed_partitions=sum(r[2] == "complete" for r in rows),
            )
            self.adapter = "mixed"
        artifact = self.report["artifacts"]["dataset"]
        if artifact.get("truncated") or artifact["rows"] != self.expected_rows:
            raise ValueError("Dataset export is truncated or disagrees with checkpoint row count")
        self.expected_hash = artifact["sha256"]
        self.expected_bytes = artifact["bytes"]
        if self.kind == "collection" and state["records_bytes"] != self.expected_bytes:
            raise ValueError("Collection checkpoint byte count disagrees with its export receipt")

    def meta(self, key):
        value = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(value[0]) if value else None

    def expected(self):
        if self.kind == "relations":
            from .related_dataset import relation_rows

            yield from relation_rows(self)
            return
        if self.kind == "documents":
            from .document_source import document_rows

            yield from document_rows(self)
            return
        if self.kind == "extraction":
            from .parquet_source import extraction_rows

            yield from extraction_rows(self)
            return
        if self.kind == "delimited":
            from .delimited_source import delimited_rows

            yield from delimited_rows(self)
            return
        if self.kind == "jsondocuments":
            from .jsondoc_source import jsondocuments_rows

            yield from jsondocuments_rows(self)
            return
        if self.kind == "jsonlines":
            from .jsonl_source import jsonlines_rows

            yield from jsonlines_rows(self)
            return
        if self.kind == "spreadsheet":
            from .spreadsheet_source import spreadsheet_rows

            yield from spreadsheet_rows(self)
            return
        if self.kind == "collection":
            after = 0
            while True:
                rows = self.db.execute(
                    "SELECT ordinal,substr(body,1,?),body_hash,length(CAST(body AS BLOB)) FROM records WHERE ordinal>? ORDER BY ordinal LIMIT 1000",
                    (self.limits.max_record_bytes + 1, after),
                )
                count = 0
                for ordinal, body, hashed, size in rows:
                    count += 1
                    after += 1
                    if ordinal != after or size > self.limits.max_record_bytes or digest(body) != hashed:
                        raise ValueError("Collection record checkpoint corrupt")
                    yield None, ordinal, hashed
                if not count:
                    return
        elif self.kind == "batch":
            for part, _, _, count, dataset_hash, index_hash, _ in self.parts:
                if not dataset_hash:
                    continue
                after, seal = 0, hashlib.sha256()
                while True:
                    rows = self.db.execute(
                        "SELECT ordinal,body_hash,identity_key,payload_hash FROM observations WHERE partition_id=? AND ordinal>? ORDER BY ordinal LIMIT 1000",
                        (part, after),
                    ).fetchall()
                    if not rows:
                        break
                    for ordinal, body, identity, payload in rows:
                        after += 1
                        if ordinal != after:
                            raise ValueError("Batch occurrence ordinal gap")
                        seal.update(canonical([ordinal, body, identity, payload]).encode())
                        yield part, ordinal, body
                if after != count or seal.hexdigest() != index_hash:
                    raise ValueError("Batch occurrence index seal changed")

    def scan(self):
        expected = self.expected() if self.db else None
        self.last_hash, self.last_count, self.last_bytes = None, 0, 0
        hashed = hashlib.sha256()
        with self.file.open("rb") as stream:
            ordinal = 0
            while True:
                raw = stream.readline(self.limits.max_record_bytes + 1)
                if not raw:
                    break
                if len(raw) > self.limits.max_record_bytes:
                    raise ValueError("Dataset record exceeds max_record_bytes")
                row = decode(raw)
                ordinal += 1
                hashed.update(raw)
                self.last_bytes += len(raw)
                provenance = {"row": ordinal}
                if expected:
                    item = next(expected, None)
                    if item is None:
                        raise ValueError("Dataset has more rows than its checkpoint")
                    part, number, body_hash = item
                    if self.kind == "batch":
                        if (
                            not isinstance(row, dict)
                            or row.get("_batch") != {"partition": part, "row": number}
                            or "record" not in row
                        ):
                            raise ValueError("Batch artifact occurrence provenance disagrees with checkpoint")
                        row = row["record"]
                        provenance.update(partition=part, partition_row=number)
                    if digest(canonical(row)) != body_hash:
                        raise ValueError("Dataset record disagrees with checkpoint body")
                    if self.kind in (
                        "extraction",
                        "delimited",
                        "jsonlines",
                        "jsondocuments",
                        "spreadsheet",
                        "documents",
                    ):
                        provenance.update(row["_source"])
                        row = row["record"]
                    elif self.kind == "relations":
                        provenance.update(row["_relation"])
                        row = row["record"]
                native = self.adapter == "tableau" or self.kind == "batch" and part in self.tableau_parts
                path = (
                    self.spec.record_path
                    if self.spec.record_path is not None
                    else "/values"
                    if native
                    else ""
                )
                selected = pointer(row, path)
                if selected is MISSING:
                    raise ValueError("Dataset record_path is missing")
                if self.spec.fields:
                    projected = {}
                    for name, p in self.spec.fields.items():
                        value = pointer(selected, p)
                        if value is MISSING and not self.spec.allow_missing_fields:
                            raise ValueError("Requested projection field is missing: " + name)
                        if value is not MISSING:
                            projected[name] = value
                    selected = projected
                body = bounded_json(selected, self.limits.max_record_bytes)
                yield ordinal, body, provenance
            if expected and next(expected, None) is not None:
                raise ValueError("Dataset is shorter than its checkpoint")
        self.check_stable()
        self.last_hash, self.last_count = hashed.hexdigest(), ordinal
        if self.db and (
            self.last_hash != self.expected_hash
            or self.last_count != self.expected_rows
            or self.last_bytes != self.expected_bytes
        ):
            raise ValueError("Dataset artifact hash or size disagrees with its receipt")
        if self.spec.expected_sha256 and self.last_hash != self.spec.expected_sha256:
            raise ValueError("Dataset differs from expected_sha256")
        if self.spec.expected_rows is not None and self.last_count != self.spec.expected_rows:
            raise ValueError("Dataset differs from expected_rows")

    def snapshot(self):
        started = time.monotonic()
        for _ in self.scan():
            if time.monotonic() - started > self.limits.max_validation_seconds:
                raise ValueError("Dataset validation time bound exceeded; raise max_validation_seconds")
        return {
            "path": str(self.file),
            "kind": self.kind,
            "sha256": self.last_hash,
            "rows": self.last_count,
            "bytes": self.last_bytes,
            "checkpoint": getattr(self, "checkpoint", None),
            "evidence": self.evidence,
        }

    def check_stable(self):
        if file_mark(self.file) != self.mark:
            raise ValueError("Dataset changed during reconciliation")
        for path, mark in getattr(self, "additional_marks", []):
            if file_mark(path) != mark:
                raise ValueError("Dataset binary pack changed during reconciliation")

    def close(self):
        if self.db:
            self.db.close()
