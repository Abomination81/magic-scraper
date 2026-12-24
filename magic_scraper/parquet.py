"""Resumable Parquet rows and embedded binaries from verified acquisition files."""

import base64
import hashlib
import json
import math
import os
import time
from contextlib import ExitStack
from pathlib import Path

from filelock import FileLock, Timeout as LockTimeout
from pydantic import Field, field_validator

from .artifacts import atomic_write
from .batch import no_symlink
from .batch_spec import digest
from .dataset_source import bounded_json, decode, file_mark
from .downloads import CHUNK
from .file_batch import FileStore, export_jsonl
from .file_source import file_source, source_identity
from .models import Model, utcnow

EMPTY = hashlib.sha256(b"").hexdigest()


class ParquetRequest(Model):
    source_dir: str = Field(min_length=1, max_length=4000)
    include: list[str] = Field(default_factory=lambda: ["*"], min_length=1, max_length=100)
    exclude: list[str] = Field(default_factory=list, max_length=100)
    batch_rows: int = Field(default=256, ge=1, le=10_000)
    max_rows_per_run: int = Field(default=1_000_000, ge=1, le=1_000_000_000)
    max_seconds: float = Field(default=1800, ge=0.01, le=86400)
    max_validation_seconds: float = Field(default=600, ge=0.01, le=86400)
    max_files: int = Field(default=100_000, ge=1, le=2_000_000)
    max_input_bytes: int = Field(default=100 * 1024**3, ge=1, le=10 * 1024**4)
    max_output_bytes: int = Field(default=100 * 1024**3, ge=1, le=10 * 1024**4)
    max_metadata_bytes: int = Field(default=2_000_000, ge=1024, le=20_000_000)
    max_footer_bytes: int = Field(default=16_000_000, ge=1024, le=100_000_000)
    max_row_group_bytes: int = Field(default=256 * 1024**2, ge=1024, le=10 * 1024**3)
    max_batch_bytes: int = Field(default=64 * 1024**2, ge=1024, le=1024**3)
    max_record_bytes: int = Field(default=2_000_000, ge=128, le=20_000_000)
    max_blob_bytes: int = Field(default=64 * 1024**2, ge=1, le=1024**3)
    max_groups: int = Field(default=1_000_000, ge=1, le=10_000_000)

    @field_validator("include", "exclude")
    @classmethod
    def patterns(cls, values):
        if any(not v or len(v) > 1000 for v in values):
            raise ValueError("Selection patterns must be nonempty and bounded")
        return values


def arrow():
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError:
        raise ValueError(
            "Parquet extraction requires the v3 parquet extra: pip install -e .[parquet]"
        ) from None
    if int(pa.__version__.split(".")[0]) != 26:
        raise ValueError("This extractor is verified with PyArrow 26; install the v3 parquet extra")
    return pa, pq


def open_parquet(path, request):
    _, pq = arrow()
    size = path.stat().st_size
    with path.open("rb") as stream:
        if size < 12 or stream.read(4) != b"PAR1":
            raise ValueError("Unsupported or malformed Parquet header (encrypted files are not supported)")
        stream.seek(-8, 2)
        footer = stream.read(8)
    if footer[4:] != b"PAR1" or int.from_bytes(footer[:4], "little") > min(
        size - 12, request.max_footer_bytes
    ):
        raise ValueError("Invalid Parquet footer or max_footer_bytes exceeded")
    return pq.ParquetFile(
        path,
        pre_buffer=False,
        memory_map=False,
        buffer_size=65536,
        arrow_extensions_enabled=False,
        page_checksum_verification=True,
        schema_depth_limit=64,
        thrift_string_size_limit=request.max_footer_bytes,
        thrift_container_size_limit=request.max_footer_bytes,
    )


def schema_check(schema):
    pa, _ = arrow()

    def check(t, depth=0):
        if depth > 64:
            raise ValueError("Parquet schema nesting exceeds 64")
        if isinstance(t, pa.ExtensionType):
            raise ValueError("Unsupported Arrow extension type: " + str(t))
        if pa.types.is_struct(t):
            if len(set(f.name for f in t)) != len(t):
                raise ValueError("Duplicate field names cannot be represented without loss")
            for f in t:
                check(f.type, depth + 1)
        elif pa.types.is_list(t) or pa.types.is_large_list(t) or pa.types.is_fixed_size_list(t):
            check(t.value_type, depth + 1)
        elif pa.types.is_map(t):
            check(t.key_type, depth + 1)
            check(t.item_type, depth + 1)
        elif pa.types.is_dictionary(t):
            check(t.value_type, depth + 1)
        elif not (
            pa.types.is_null(t)
            or pa.types.is_boolean(t)
            or pa.types.is_integer(t)
            or pa.types.is_floating(t)
            or pa.types.is_decimal(t)
            or pa.types.is_temporal(t)
            or pa.types.is_string(t)
            or pa.types.is_large_string(t)
            or pa.types.is_binary(t)
            or pa.types.is_large_binary(t)
            or pa.types.is_fixed_size_binary(t)
        ):
            raise ValueError("Unsupported Arrow type: " + str(t))

    check(pa.struct(list(schema)))


class ExtractionStop(Exception):
    pass


class ParquetJob:
    def __init__(self, request, directory):
        self.request = request
        self.directory = Path(directory).expanduser().absolute()
        self.source = file_source(request.source_dir, request)
        self.store = self.pack = None
        self.added = 0
        self.reason = ""
        self.started = time.monotonic()

    def tick(self, *, validation=False):
        limit = self.request.max_validation_seconds if validation else self.request.max_seconds
        if time.monotonic() - self.started > limit:
            if validation:
                raise ValueError("Extraction checkpoint validation time bound exceeded")
            raise ExtractionStop("extraction_time_budget_exhausted")

    def initialize(self):
        db, req = self.store.db, self.request
        db.executescript("""
          CREATE TABLE IF NOT EXISTS sources(id TEXT PRIMARY KEY,body TEXT NOT NULL,seal TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS groups(source TEXT NOT NULL REFERENCES sources(id),number INTEGER NOT NULL,
            expected INTEGER NOT NULL,next_row INTEGER NOT NULL DEFAULT 0,chain TEXT NOT NULL,
            complete INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(source,number));
          CREATE TABLE IF NOT EXISTS records(source TEXT NOT NULL,group_no INTEGER NOT NULL,group_row INTEGER NOT NULL,
            file_row INTEGER NOT NULL,body TEXT NOT NULL,hash TEXT NOT NULL,bytes INTEGER NOT NULL,
            PRIMARY KEY(source,file_row),FOREIGN KEY(source,group_no) REFERENCES groups(source,number));
          CREATE TABLE IF NOT EXISTS blobs(hash TEXT PRIMARY KEY,offset INTEGER NOT NULL,bytes INTEGER NOT NULL);
        """)
        identity = {
            "codec": 1,
            "source_dir": str(self.source.path),
            "include": req.include,
            "exclude": req.exclude,
        }
        existing = self.store.get("identity")
        if existing and existing != identity:
            raise ValueError("Extraction source/selection contract changed; use a new output directory")
        self.source.open()
        self.source.prepare()
        count = selected = group_count = 0
        with db:
            for row in self.source.files():
                count += 1
                eligible, named = self.source.selection(row["id"], req.include, req.exclude)
                row["selected"] = eligible and (named or row["magic"] == b"PAR1".hex())
                row["file_mark"] = row.pop("mark")
                if row["selected"]:
                    selected += 1
                    with open_parquet(Path(row["file"]), req) as reader:
                        schema_check(reader.schema_arrow)
                        schema = reader.schema_arrow.serialize().to_pybytes()
                        if len(schema) > req.max_metadata_bytes:
                            raise ValueError("Arrow schema exceeds max_metadata_bytes")
                        row.update(
                            rows=reader.metadata.num_rows,
                            schema=base64.b64encode(schema).decode(),
                            schema_text=str(reader.schema_arrow),
                            groups=[],
                        )
                        for i in range(reader.num_row_groups):
                            group = reader.metadata.row_group(i)
                            if group.total_byte_size > req.max_row_group_bytes:
                                raise ValueError("Parquet row group exceeds max_row_group_bytes")
                            group_count += 1
                            if group_count > req.max_groups:
                                raise ValueError("Parquet inventory exceeds max_groups")
                            row["groups"].append(
                                {"rows": group.num_rows, "uncompressed_bytes": group.total_byte_size}
                            )
                        if sum(g["rows"] for g in row["groups"]) != row["rows"]:
                            raise ValueError("Parquet footer row totals disagree")
                body = bounded_json(row, req.max_metadata_bytes)
                seal = source_identity(row)
                previous = db.execute("SELECT body,seal FROM sources WHERE id=?", (row["id"],)).fetchone()
                if existing:
                    if previous != (body, seal):
                        raise ValueError("Acquired source changed; use a new extraction generation")
                else:
                    db.execute("INSERT INTO sources VALUES (?,?,?)", (row["id"], body, seal))
                    for i, group in enumerate(row.get("groups", [])):
                        db.execute(
                            "INSERT INTO groups(source,number,expected,chain) VALUES (?,?,?,?)",
                            (row["id"], i, group["rows"], EMPTY),
                        )
            if db.execute("SELECT count(*) FROM sources").fetchone()[0] != count:
                raise ValueError("Acquired file inventory changed")
            if not selected:
                raise ValueError("No selected Parquet files in the acquired file queue")
            self.store.set("identity", identity)
            associations = self.source.report["artifacts"]["associations"]
            prior = self.store.get("associations")
            if prior and prior != associations:
                raise ValueError("Acquisition source associations changed")
            self.store.set("associations", associations)
        pack = self.directory / "blobs.bin"
        no_symlink(pack)
        fd = os.open(pack, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        self.pack = os.fdopen(fd, "r+b")
        self.validate()

    def validate(self):
        db = self.store.db
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Extraction checkpoint references are corrupt")
        self.record_bytes = self.pack_bytes = 0
        for hashed, offset, size in db.execute(
            "SELECT hash,offset,bytes FROM blobs ORDER BY offset,bytes,hash"
        ):
            self.tick(validation=True)
            if offset != self.pack_bytes or size < 0 or size > self.request.max_blob_bytes:
                raise ValueError("Binary pack index is corrupt or exceeds blob bound")
            self.pack.seek(offset)
            check, remaining = hashlib.sha256(), size
            while remaining:
                chunk = self.pack.read(min(CHUNK, remaining))
                if not chunk:
                    raise ValueError("Binary pack is shorter than checkpoint")
                check.update(chunk)
                remaining -= len(chunk)
            if check.hexdigest() != hashed:
                raise ValueError("Binary pack content hash mismatch")
            self.pack_bytes += size
        # A terminated transaction may leave uncommitted suffix bytes, never committed data.
        if self.pack.seek(0, 2) < self.pack_bytes:
            raise ValueError("Binary pack is shorter than checkpoint")
        self.pack.truncate(self.pack_bytes)
        for key, body, seal in db.execute("SELECT id,body,seal FROM sources ORDER BY id"):
            source = decode(body)
            if source_identity(source) != seal or source["id"] != key:
                raise ValueError("Extraction source seal changed")
            groups = db.execute(
                "SELECT number,expected,next_row,chain,complete FROM groups WHERE source=? ORDER BY number",
                (key,),
            ).fetchall()
            if [(n, count) for n, count, *_ in groups] != [
                (i, g["rows"]) for i, g in enumerate(source.get("groups", []))
            ]:
                raise ValueError("Extraction row-group inventory changed")
            position = 0
            for number, expected, saved, chain, complete in groups:
                seen, check = 0, EMPTY
                for group_row, file_row, raw, hashed, size in db.execute(
                    "SELECT group_row,file_row,body,hash,bytes FROM records WHERE source=? AND group_no=? ORDER BY group_row",
                    (key, number),
                ):
                    self.tick(validation=True)
                    seen += 1
                    if (
                        group_row != seen
                        or file_row != position + seen
                        or digest(raw) != hashed
                        or len(raw.encode()) + 1 != size
                        or size > self.request.max_record_bytes
                    ):
                        raise ValueError("Extraction row checkpoint corrupt")
                    value = decode(raw)
                    if (
                        value.get("_source")
                        != {"file": key, "row_group": number, "row_in_group": seen, "row_in_file": file_row}
                        or "record" not in value
                    ):
                        raise ValueError("Extraction row provenance corrupt")
                    check = digest(check + hashed)
                    self.record_bytes += size
                if seen != saved or seen > expected or check != chain or complete and seen != expected:
                    raise ValueError("Extraction cursor/count/chain mismatch")
                position += expected
        if self.record_bytes + self.pack_bytes > self.request.max_output_bytes:
            raise ValueError("Existing extraction exceeds max_output_bytes")

    def blob(self, value):
        if len(value) > self.request.max_blob_bytes:
            raise ExtractionStop("max_blob_bytes_exceeded")
        hashed = hashlib.sha256(value).hexdigest()
        row = self.store.db.execute("SELECT offset,bytes FROM blobs WHERE hash=?", (hashed,)).fetchone()
        if row:
            offset, size = row
            if size != len(value):
                raise ValueError("Binary hash collision/size mismatch")
        else:
            if self.record_bytes + self.pack_bytes + len(value) > self.request.max_output_bytes:
                raise ExtractionStop("output_byte_budget_exhausted")
            offset, size = self.pack_bytes, len(value)
            self.pack.seek(offset)
            self.pack.write(value)
            self.pack_bytes += size
            self.store.db.execute("INSERT INTO blobs VALUES (?,?,?)", (hashed, offset, size))
        return {"$binary": {"sha256": hashed, "offset": offset, "bytes": size}}

    def value(self, scalar):
        pa, _ = arrow()
        t = scalar.type
        if not scalar.is_valid:
            return None
        if pa.types.is_struct(t):
            return {f.name: self.value(scalar[f.name]) for f in t}
        if pa.types.is_list(t) or pa.types.is_large_list(t) or pa.types.is_fixed_size_list(t):
            return [self.value(s) for s in scalar.values]
        if pa.types.is_map(t):
            return {
                "$map": [
                    [self.value(k), self.value(v)]
                    for k, v in zip(scalar.values.field(0), scalar.values.field(1))
                ]
            }
        if pa.types.is_dictionary(t):
            return self.value(scalar.value)
        if pa.types.is_binary(t) or pa.types.is_large_binary(t) or pa.types.is_fixed_size_binary(t):
            return self.blob(scalar.as_py())
        if pa.types.is_decimal(t):
            return {"$decimal": str(scalar.as_py())}
        if pa.types.is_temporal(t):
            integer = pa.int32() if pa.types.is_date32(t) or pa.types.is_time32(t) else pa.int64()
            return {"$temporal": {"type": str(t), "value": scalar.cast(integer).as_py()}}
        value = scalar.as_py()
        if isinstance(value, float) and not math.isfinite(value):
            return {"$float": "nan" if math.isnan(value) else "inf" if value > 0 else "-inf"}
        return value

    def extract(self):
        db = self.store.db
        self.started = time.monotonic()
        for key, body in db.execute("SELECT id,body FROM sources ORDER BY id"):
            source = decode(body)
            if not source["selected"]:
                continue
            path, position = Path(source["file"]), 0
            mark = file_mark(path)
            if list(mark) != source["file_mark"]:
                raise ValueError("Source changed after inventory validation")
            with open_parquet(path, self.request) as reader:
                for number, group in enumerate(source["groups"]):
                    saved, chain, complete = db.execute(
                        "SELECT next_row,chain,complete FROM groups WHERE source=? AND number=?",
                        (key, number),
                    ).fetchone()
                    if complete:
                        position += group["rows"]
                        continue
                    seen = 0
                    for batch in reader.iter_batches(
                        batch_size=self.request.batch_rows, row_groups=[number], use_threads=False
                    ):
                        self.tick()
                        if batch.nbytes > self.request.max_batch_bytes:
                            raise ExtractionStop("max_batch_bytes_exceeded")
                        before_pack, before_bytes, before_added = (
                            self.pack_bytes,
                            self.record_bytes,
                            self.added,
                        )
                        stopped = False
                        try:
                            with db:
                                for index in range(batch.num_rows):
                                    if seen >= saved and self.added >= self.request.max_rows_per_run:
                                        stopped = True
                                        break
                                    seen += 1
                                    if seen <= saved:
                                        continue
                                    self.tick()
                                    if seen > group["rows"]:
                                        raise ValueError("Reader returned more rows than its footer")
                                    values = {
                                        f.name: self.value(batch.column(i)[index])
                                        for i, f in enumerate(batch.schema)
                                    }
                                    value = {
                                        "_source": {
                                            "file": key,
                                            "row_group": number,
                                            "row_in_group": seen,
                                            "row_in_file": position + seen,
                                        },
                                        "record": values,
                                    }
                                    raw = bounded_json(value, self.request.max_record_bytes - 1)
                                    size = len(raw.encode()) + 1
                                    if (
                                        self.record_bytes + self.pack_bytes + size
                                        > self.request.max_output_bytes
                                    ):
                                        raise ExtractionStop("output_byte_budget_exhausted")
                                    hashed = digest(raw)
                                    db.execute(
                                        "INSERT INTO records VALUES (?,?,?,?,?,?,?)",
                                        (key, number, seen, position + seen, raw, hashed, size),
                                    )
                                    chain = digest(chain + hashed)
                                    self.record_bytes += size
                                    self.added += 1
                                self.pack.flush()
                                os.fsync(self.pack.fileno())
                                db.execute(
                                    "UPDATE groups SET next_row=?,chain=? WHERE source=? AND number=?",
                                    (seen, chain, key, number),
                                )
                        except BaseException:
                            self.pack_bytes, self.record_bytes, self.added = (
                                before_pack,
                                before_bytes,
                                before_added,
                            )
                            self.pack.truncate(before_pack)
                            raise
                        if stopped:
                            raise ExtractionStop("row_budget_exhausted")
                    if seen != group["rows"]:
                        raise ValueError("Reader row count disagrees with Parquet footer")
                    with db:
                        db.execute("UPDATE groups SET complete=1 WHERE source=? AND number=?", (key, number))
                    position += seen
            if file_mark(path) != mark:
                raise ValueError("Source changed during extraction")

    def report(self):
        db = self.store.db
        for (body,) in db.execute("SELECT body FROM sources"):
            row = decode(body)
            if list(file_mark(Path(row["file"]))) != row["file_mark"]:
                raise ValueError("Source changed during extraction")
        groups, complete, expected, rows = db.execute(
            "SELECT count(*),coalesce(sum(complete),0),coalesce(sum(expected),0),coalesce(sum(next_row),0) FROM groups"
        ).fetchone()
        accepted = groups == complete and rows == expected and not self.reason
        sources = export_jsonl(
            self.directory / "sources.jsonl",
            (decode(body) for (body,) in db.execute("SELECT body FROM sources ORDER BY id")),
        )
        records = export_jsonl(
            self.directory / "records.jsonl",
            (decode(body) for (body,) in db.execute("SELECT body FROM records ORDER BY source,file_row")),
        )
        blobs = export_jsonl(
            self.directory / "blobs.jsonl",
            (
                {"sha256": h, "offset": o, "bytes": n}
                for h, o, n in db.execute("SELECT hash,offset,bytes FROM blobs ORDER BY offset,bytes,hash")
            ),
        )
        associations = export_jsonl(self.directory / "associations.jsonl", self.source.associations())
        report = {
            "schema_version": 1,
            "status": "complete" if accepted else "partial",
            "accepted": accepted,
            "reason": self.reason,
            "rows": rows,
            "expected_rows": expected,
            "rows_added_this_run": self.added,
            "row_groups": groups,
            "completed_row_groups": complete,
            "unique_blobs": blobs["rows"],
            "binary_bytes": self.pack_bytes,
            "record_bytes": self.record_bytes,
            "coverage": "all_rows_and_columns_of_selected_acquired_parquet_files",
            "source_scope": "verified_file_queue_payloads; source dataset completeness is inherited, not inferred",
            "artifacts": {
                "dataset": records,
                "sources": sources,
                "blobs": blobs,
                "associations": associations,
                "binary_pack": str(self.directory / "blobs.bin"),
                "checkpoint": str(self.directory / "extract.sqlite3"),
            },
            "updated_at": utcnow(),
        }
        no_symlink(self.directory / "report.json")
        atomic_write(self.directory / "report.json", json.dumps(report, indent=2))
        with db:
            self.store.set("report", report)
        return report

    def run(self):
        arrow()
        no_symlink(self.directory)
        if self.directory == self.source.path or self.directory in self.source.path.parents:
            raise ValueError("Extraction output must not replace its source directory")
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        no_symlink(self.directory / "extract.lock")
        try:
            with ExitStack() as stack:
                for path in sorted((self.directory / "extract.lock", self.source.path / "files.lock")):
                    stack.enter_context(FileLock(path, timeout=0))
                if not (self.directory / "extract.sqlite3").exists() and any(
                    p.name != "extract.lock" for p in self.directory.iterdir()
                ):
                    raise ValueError("Choose an empty extraction output directory")
                self.store = FileStore(self.directory, "extract")
                self.initialize()
                try:
                    self.extract()
                except ExtractionStop as exc:
                    self.reason = str(exc)
                return self.report()
        except LockTimeout:
            return {"status": "busy", "accepted": False, "reason": "Source or extraction is in use"}
        finally:
            if self.pack:
                self.pack.close()
            if self.store:
                self.store.close()
            self.source.close()


def extract_parquet(request, output):
    return ParquetJob(request, output).run()
