"""Durable JSONL file queues: one transfer per URL, every association retained."""

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path
from urllib.parse import unquote

from filelock import FileLock, Timeout as LockTimeout
from pydantic import Field, field_validator, model_serializer, model_validator

from .access import REPAIR
from .artifacts import atomic_write
from .batch import no_symlink
from .batch_spec import digest, read_json
from .dataset_source import bounded_json, decode, file_mark
from .downloads import CHUNK, DownloadRequest, Downloader
from .hub_access import HubFileRead
from .arcgis_access import ArcGISAttachmentRead, ArcGISGraphAttachmentRead
from .metadata_store import MetadataStore
from .models import Model, utcnow
from .recipes import canonical
from .sessions import ProfileLease
from .urls import clean, fetch_url, normalize_url, safe_url


class FileItem(Model):
    url: str = Field(min_length=1, max_length=8000)
    name: str = Field(default="", max_length=2000)
    content_type: str = Field(default="", max_length=300)
    expected_size: int | None = Field(default=None, ge=0, le=10 * 1024**4, strict=True)
    expected_sha256: str = ""
    provenance: dict = Field(default_factory=dict)
    native_read: HubFileRead | ArcGISGraphAttachmentRead | ArcGISAttachmentRead | None = None

    @model_validator(mode="after")
    def native_contract(self):
        if self.native_read and (
            self.url != self.native_read.file_url()
            or self.expected_size != self.native_read.expected_size
            or self.expected_sha256 != self.native_read.expected_sha256
        ):
            raise ValueError("File item differs from its native read descriptor")
        return self

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        if self.native_read is None:
            value.pop("native_read", None)
        return value

    @field_validator("url")
    @classmethod
    def valid_url(cls, value):
        if "[REDACTED]" in unquote(value):
            raise ValueError("Redacted URLs cannot be replayed; use an original private manifest")
        return fetch_url(normalize_url(value))

    @field_validator("expected_sha256")
    @classmethod
    def valid_hash(cls, value):
        return DownloadRequest.valid_hash(value)

    @property
    def id(self):
        return digest(self.url)

    def transfer_contract(self):
        values = [self.url, self.expected_size, self.expected_sha256, self.content_type]
        if self.native_read is not None:
            values.append(self.native_read.model_dump())
        return canonical(values)


class FileBatchOptions(Model):
    access_profile: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
    profiles_dir: str | None = Field(default=None, max_length=4000)
    allowed_hosts: list[str] = Field(default_factory=list, max_length=30)
    anonymous_redirect_hosts: list[str] = Field(default_factory=list, max_length=30)
    allow_private: bool = False
    respect_robots: bool = True
    allow_html: bool = False
    timeout: float = Field(default=30, ge=0.1, le=120)
    delay: float = Field(default=0.1, ge=0, le=30)
    retries: int = Field(default=3, ge=0, le=10)
    retry_failed: bool = False
    max_files_per_run: int = Field(default=100, ge=1, le=1_000_000)
    max_requests: int = Field(default=1000, ge=1, le=1_000_000)
    max_total_bytes: int = Field(default=10 * 1024**3, ge=1, le=10 * 1024**4)
    max_file_bytes: int = Field(default=10 * 1024**3, ge=1, le=10 * 1024**4)
    max_output_bytes: int = Field(default=100 * 1024**3, ge=1, le=10 * 1024**4)
    max_seconds: float = Field(default=1800, ge=0.1, le=86400)
    max_manifest_bytes: int = Field(default=1024**3, ge=1, le=10 * 1024**3)
    max_line_bytes: int = Field(default=128_000, ge=128, le=2_000_000)
    max_items: int = Field(default=2_000_000, ge=1, le=100_000_000)
    max_validation_seconds: float = Field(default=600, ge=0.01, le=86400)

    @field_validator("allowed_hosts", "anonymous_redirect_hosts")
    @classmethod
    def valid_hosts(cls, values):
        return DownloadRequest.valid_hosts(values)


def profile_state(options, *, with_policy=False, allow_expired=False):
    values = profile_details(options, allow_expired=allow_expired)
    return values[:4] if with_policy else values[:3]


def profile_details(options, *, allow_expired=False):
    """Read identity, revision, restrictions, policy and expiry under one lease."""
    if not options.access_profile:
        return None, None, {}, "legacy_origin", False
    lease = ProfileLease(options.access_profile, options.profiles_dir, allow_expired=allow_expired)
    try:
        return (
            lease.data["id"],
            lease.data["revision"],
            dict(lease.data.get("access", {})),
            lease.data.get("credential_policy", "legacy_origin"),
            lease.data["expires_at"] <= time.time(),
        )
    finally:
        lease.close()


def repaired_states(states):
    """Allow an explicit repair retry, without discarding Retry-After deadlines."""
    return {
        host: {
            k: v
            for k, v in value.items()
            if k not in {"routes", "operations"} and not (k == "kind" and v in REPAIR)
        }
        for host, value in states.items()
    }


class FileStore(MetadataStore):
    def __init__(self, directory, name="files"):
        self.directory = directory
        for suffix in (".sqlite3", ".sqlite3-wal", ".sqlite3-shm"):
            no_symlink(directory / (name + suffix))
        path = directory / (name + ".sqlite3")
        existing = path.exists()
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
        self.db = sqlite3.connect(path, timeout=5)
        self.db.execute("PRAGMA trusted_schema=OFF")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA cache_size=-4096")
        self.db.execute("PRAGMA temp_store=FILE")
        if (
            existing
            and self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone()
            and not self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
            ).fetchone()
        ):
            self.db.close()
            raise ValueError("Unrecognized file queue checkpoint")
        if existing and self.db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            self.db.close()
            raise ValueError("File queue checkpoint integrity failed")
        self.db.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
        self.db.commit()

    def close(self):
        self.db.close()


def export_jsonl(path, rows, *, expected=None):
    """Stream a replaceable derived artifact; SQLite remains the durable authority."""
    no_symlink(path)
    tmp = path.with_name(path.name + ".tmp")
    no_symlink(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    hashed, count, size = hashlib.sha256(), 0, 0
    try:
        with os.fdopen(fd, "wb") as stream:
            for row in rows:
                raw = (canonical(row) + "\n").encode()
                stream.write(raw)
                hashed.update(raw)
                size += len(raw)
                count += 1
            stream.flush()
            os.fsync(stream.fileno())
        receipt = {"path": str(path), "sha256": hashed.hexdigest(), "rows": count, "bytes": size}
        if expected is not None and receipt != expected:
            raise ValueError("Saved export differs from its expected receipt")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return receipt


class FileBatch:
    def __init__(self, manifest, directory, options, *, client=None, initial_access=None):
        self.manifest = Path(manifest).expanduser().absolute()
        self.directory = Path(directory).expanduser().absolute()
        self.options, self.client = options, client
        self.initial_access = initial_access or {}
        self.started = time.monotonic()
        self.requests = self.received = self.written = self.attempted = 0
        self.deferred = 0
        self.store = None

    def time_check(self, started):
        if time.monotonic() - started > self.options.max_validation_seconds:
            raise ValueError("File validation time bound exceeded; raise max_validation_seconds")

    def initialize(self):
        opts, db, store = self.options, self.store.db, self.store
        db.executescript("""
          CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY,item TEXT NOT NULL,contract TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',result TEXT,attempts INTEGER NOT NULL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS associations(ordinal INTEGER PRIMARY KEY,task TEXT NOT NULL
            REFERENCES tasks(id),item TEXT NOT NULL);
          CREATE INDEX IF NOT EXISTS associations_task ON associations(task);
        """)
        no_symlink(self.manifest)
        if not self.manifest.is_file() or self.manifest.stat().st_size > opts.max_manifest_bytes:
            raise ValueError("File manifest missing or exceeds max_manifest_bytes")
        self.identity, revision, access, policy, self.expired = profile_details(opts, allow_expired=True)
        old_identity = store.get("identity")
        semantic = {"schema_version": 1, "access_identity": self.identity, "allow_html": opts.allow_html}
        if old_identity and old_identity != semantic:
            raise ValueError("File queue access identity or contract changed; choose a new directory")
        existing = store.get("manifest")
        mark, hashed, count, size = file_mark(self.manifest), hashlib.sha256(), 0, 0
        started = time.monotonic()
        with db:
            # A crash before commit leaves no partially imported manifest.
            with self.manifest.open("rb") as stream:
                while raw := stream.readline(opts.max_line_bytes + 1):
                    if len(raw) > opts.max_line_bytes:
                        raise ValueError("File manifest line exceeds max_line_bytes")
                    item = FileItem.model_validate(decode(raw))
                    body = bounded_json(item.model_dump(), opts.max_line_bytes)
                    count += 1
                    size += len(raw)
                    hashed.update(raw)
                    if count > opts.max_items or size > opts.max_manifest_bytes:
                        raise ValueError("File manifest exceeds item or byte bound")
                    self.time_check(started)
                    if existing:
                        row = db.execute(
                            "SELECT task,item FROM associations WHERE ordinal=?", (count,)
                        ).fetchone()
                        task = db.execute("SELECT contract FROM tasks WHERE id=?", (item.id,)).fetchone()
                        if row != (item.id, body) or task != (item.transfer_contract(),):
                            raise ValueError("File manifest or checkpoint changed; choose a new directory")
                    else:
                        db.execute(
                            "INSERT OR IGNORE INTO tasks(id,item,contract) VALUES (?,?,?)",
                            (item.id, body, item.transfer_contract()),
                        )
                        if (
                            db.execute("SELECT contract FROM tasks WHERE id=?", (item.id,)).fetchone()[0]
                            != item.transfer_contract()
                        ):
                            raise ValueError("Conflicting expected size/checksum for the same URL")
                        db.execute("INSERT INTO associations VALUES (?,?,?)", (count, item.id, body))
            receipt = {"sha256": hashed.hexdigest(), "bytes": size, "associations": count}
            if file_mark(self.manifest) != mark or existing and existing != receipt:
                raise ValueError("File manifest changed; choose a new directory")
            if db.execute("SELECT count(*) FROM associations").fetchone()[0] != count:
                raise ValueError("File manifest checkpoint has extra associations")
            if db.execute(
                "SELECT 1 FROM tasks t WHERE NOT EXISTS(SELECT 1 FROM associations a WHERE a.task=t.id) LIMIT 1"
            ).fetchone():
                raise ValueError("File queue has an orphaned task")
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("File queue has an orphaned association")
            for key, body, contract in db.execute("SELECT id,item,contract FROM tasks"):
                item = FileItem.model_validate(decode(body))
                if item.id != key or item.transfer_contract() != contract:
                    raise ValueError("File task checkpoint is corrupt")
            store.set("identity", semantic)
            store.set("manifest", receipt)
            states = {**store.get("access", {}), **access, **self.initial_access}
            if (
                not self.expired
                and policy != "scoped"
                and (opts.retry_failed or old_identity and revision != store.get("profile_revision"))
            ):
                states = repaired_states(states)
            store.set("access", states)
            store.set("profile_revision", revision)
        self.manifest_mark = mark

    def path(self, key):
        path = self.directory / "files" / (key + ".bin")
        for suffix in ("", ".part", ".download.json", ".lock"):
            no_symlink(path.with_name(path.name + suffix))
        return path

    def validate_files(self):
        started, stored = time.monotonic(), 0
        for key, body, status, result in self.store.db.execute("SELECT id,item,status,result FROM tasks"):
            path = self.path(key)
            part, receipt_path = (
                path.with_name(path.name + ".part"),
                path.with_name(path.name + ".download.json"),
            )
            item = FileItem.model_validate(decode(body))
            if receipt_path.exists():
                receipt = read_json(receipt_path, 1_000_000)[0]
                if receipt.get("source_hash") != key or receipt.get("access_identity") != self.identity:
                    raise ValueError("File receipt source or access identity changed")
            else:
                receipt = {}
            if path.exists():
                if receipt.get("status") not in ("complete", "finalizing"):
                    raise ValueError("File output has no completion receipt")
                hashed, mark = hashlib.sha256(), file_mark(path)
                with path.open("rb") as stream:
                    while chunk := stream.read(CHUNK):
                        hashed.update(chunk)
                        self.time_check(started)
                if (
                    mark != file_mark(path)
                    or path.stat().st_size != receipt.get("bytes")
                    or hashed.hexdigest() != receipt.get("prefix_sha256")
                ):
                    raise ValueError("Completed file failed local integrity verification")
                if item.expected_sha256 and hashed.hexdigest() != item.expected_sha256:
                    raise ValueError("Completed file expected checksum mismatch")
                stored += path.stat().st_size
                if status == "complete":
                    saved = decode(result or "{}")
                    if (
                        saved.get("sha256") != hashed.hexdigest()
                        or item.expected_size is not None
                        and path.stat().st_size != item.expected_size
                    ):
                        raise ValueError("Completed task disagrees with its file")
                    if isinstance(item.native_read, ArcGISAttachmentRead):
                        if saved.get("integrity") == "expected_git_sha1_verified":
                            saved["integrity"] = "local_sha256_and_http_framing"
                            with self.store.db:
                                self.store.db.execute(
                                    "UPDATE tasks SET result=? WHERE id=?", (canonical(saved), key)
                                )
                        if receipt.get("integrity") == "expected_git_sha1_verified":
                            receipt["integrity"] = "local_sha256_and_http_framing"
                            atomic_write(receipt_path, json.dumps(receipt, indent=2))
            elif status == "complete":
                raise ValueError("Completed file is missing")
            if part.exists():
                if path.exists():
                    raise ValueError("Both partial and completed file exist")
                if not receipt or part.stat().st_size < receipt.get("bytes", 0):
                    raise ValueError("Partial file is missing its committed checkpoint")
                stored += part.stat().st_size
            self.time_check(started)
        return stored

    def results(self):
        for ordinal, key, item, status, result in self.store.db.execute(
            "SELECT a.ordinal,a.task,a.item,t.status,t.result FROM associations a JOIN tasks t ON t.id=a.task ORDER BY a.ordinal"
        ):
            value = decode(item)
            yield {
                "ordinal": ordinal,
                "task": key,
                "item": clean(value),
                "status": status,
                "file": str(self.path(key)),
                "result": {
                    k: v
                    for k, v in (decode(result) if result else {}).items()
                    if k in ("sha256", "bytes", "content_type", "integrity", "reason")
                },
            }

    def task_results(self):
        for key, body, status, attempts, result in self.store.db.execute(
            "SELECT id,item,status,attempts,result FROM tasks ORDER BY id"
        ):
            yield {
                "task": key,
                "item": clean(decode(body)),
                "status": status,
                "attempts": attempts,
                "file": str(self.path(key)),
                "result": decode(result) if result else None,
            }

    async def collect(self):
        opts, store, db = self.options, self.store, self.store.db
        stored = self.validate_files()
        self.started = time.monotonic()  # Local validation/export is outside the network deadline.
        automatic = {"pending", "partial", "size_limit", "rate_limited", "busy"}
        for key, body, status in db.execute("SELECT id,item,status FROM tasks ORDER BY id"):
            if status not in automatic and not (opts.retry_failed and status in {"failed", "blocked"}):
                continue
            if self.expired:
                self.deferred += 1
                continue
            remaining_time = opts.max_seconds - (time.monotonic() - self.started)
            if (
                self.attempted >= opts.max_files_per_run
                or self.requests >= opts.max_requests
                or self.received >= opts.max_total_bytes
                or remaining_time < 0.1
            ):
                break
            item, path = FileItem.model_validate(decode(body)), self.path(key)
            part = path.with_name(path.name + ".part")
            old_size = path.stat().st_size if path.exists() else part.stat().st_size if part.exists() else 0
            available = opts.max_output_bytes - stored + old_size
            if available < 1 and item.expected_size != 0:
                break
            request = DownloadRequest(
                **{
                    k: getattr(opts, k)
                    for k in (
                        "access_profile",
                        "profiles_dir",
                        "allowed_hosts",
                        "anonymous_redirect_hosts",
                        "allow_private",
                        "respect_robots",
                        "allow_html",
                        "timeout",
                        "max_validation_seconds",
                        "delay",
                        "retries",
                    )
                },
                url=item.url,
                expected_sha256=item.expected_sha256,
                native_read=item.native_read,
                max_seconds=remaining_time,
                max_requests=min(1000, opts.max_requests - self.requests),
                max_bytes=max(
                    1,
                    min(
                        opts.max_file_bytes,
                        available,
                        item.expected_size if item.expected_size is not None else opts.max_file_bytes,
                    ),
                ),
                transfer_budget=opts.max_total_bytes - self.received,
            )
            downloader = Downloader(request, path, client=self.client)
            current_identity = (
                downloader.transport.profile.data["id"] if downloader.transport.profile else None
            )
            if current_identity != self.identity:
                await downloader.transport.close()
                raise ValueError("Access profile identity changed during collection")
            downloader.transport.access.states.update(store.get("access", {}))
            self.attempted += 1
            try:
                result = await downloader.run()
            finally:
                await downloader.transport.close()
                self.requests += downloader.transport.requests
                self.received += downloader.received + downloader.transport.bytes
                self.written += downloader.transferred
                with db:
                    store.set("access", downloader.transport.access.states)
                    store.set(
                        "profile_revision",
                        downloader.transport.profile.data["revision"]
                        if downloader.transport.profile
                        else None,
                    )
            if (
                result["status"] == "complete"
                and item.expected_size is not None
                and result["bytes"] != item.expected_size
            ):
                result.update(
                    status="size_mismatch", reason="Downloaded bytes differ from manifest expected_size"
                )
            expected_type = item.content_type.lower().split(";")[0].strip().replace("image/jpg", "image/jpeg")
            received_type = (
                result.get("content_type", "").split(";")[0].strip().replace("image/jpg", "image/jpeg")
            )
            if (
                result["status"] == "complete"
                and expected_type
                and received_type not in (expected_type, "application/octet-stream", "")
            ):
                result.update(
                    status="content_type_mismatch", reason="Response content type differs from manifest"
                )
            new_size = path.stat().st_size if path.exists() else part.stat().st_size if part.exists() else 0
            stored += new_size - old_size
            with db:
                db.execute(
                    "UPDATE tasks SET status=?,result=?,attempts=attempts+1 WHERE id=?",
                    (result["status"], canonical(result), key),
                )
        if file_mark(self.manifest) != self.manifest_mark:
            raise ValueError("File manifest changed during collection; retained files need a new generation")
        # Every completed file was either hashed before this run or just verified by Downloader.
        counts = dict(db.execute("SELECT status,count(*) FROM tasks GROUP BY status"))
        total = sum(counts.values())
        complete = counts.get("complete", 0) == total
        associations = export_jsonl(self.directory / "associations.jsonl", self.results())
        files = export_jsonl(self.directory / "files.jsonl", self.task_results())
        report = {
            "schema_version": 1,
            "status": "complete" if complete else "partial",
            "accepted": complete,
            "coverage": "manifest_associations_only",
            "manifest": store.get("manifest"),
            "files": total,
            "states": counts,
            "stored_payload_bytes": stored,
            "requests_this_run": self.requests,
            "body_bytes_received_this_run": self.received,
            "bytes_written_this_run": self.written,
            "files_attempted_this_run": self.attempted,
            "deferred": {"reason": "access:profile_expired", "files": self.deferred}
            if self.deferred
            else None,
            "access": {"origin_states": store.get("access", {})},
            "updated_at": utcnow(),
            "integrity": "local_sha256_http_framing_and_manifest_constraints",
            "network_budget_note": "Counted bytes include file chunks and retained robots metadata, not all wire traffic. One file chunk plus bounded metadata may cross the stop threshold.",
            "artifacts": {
                "associations": associations,
                "files": files,
                "checkpoint": str(self.directory / "files.sqlite3"),
            },
        }
        no_symlink(self.directory / "report.json")
        atomic_write(self.directory / "report.json", json.dumps(report, indent=2))
        return report

    async def run(self):
        no_symlink(self.directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        no_symlink(self.directory / "files.lock")
        lock = FileLock(self.directory / "files.lock", timeout=0)
        try:
            lock.acquire()
        except LockTimeout:
            return {"status": "busy", "accepted": False, "reason": "Another process owns the file queue"}
        try:
            if not (self.directory / "files.sqlite3").exists() and any(
                p.name != "files.lock" for p in self.directory.iterdir()
            ):
                raise ValueError("Choose an empty file queue output directory")
            self.store = FileStore(self.directory)
            self.initialize()
            return await self.collect()
        except (ValueError, OSError) as exc:
            # Counts are updated in each transfer's finally block even when it fails.
            exc.session_metrics = {"requests": self.requests, "response_bytes": self.received}
            raise
        finally:
            if self.store:
                self.store.close()
            lock.release()


async def download_batch(manifest, output, options, *, client=None, initial_access=None):
    return await FileBatch(manifest, output, options, client=client, initial_access=initial_access).run()


def plan_downloads(report_file, output_file):
    report_file, output_file = (
        Path(report_file).expanduser().absolute(),
        Path(output_file).expanduser().absolute(),
    )
    no_symlink(report_file)
    report, source_hash = read_json(report_file)
    nodes = report.get("graph", {}).get("nodes") if isinstance(report, dict) else None
    if not isinstance(nodes, list):
        raise ValueError("Use a saved site discovery report with graph.nodes")
    skipped = []

    def items():
        for node in nodes:
            if not isinstance(node, dict) or node.get("kind") != "download":
                continue
            try:
                item = FileItem(
                    url=node["url"],
                    name=node.get("label", ""),
                    provenance={
                        "discovery_report_sha256": source_hash,
                        "node": node.get("id"),
                        "evidence_ids": node.get("evidence_ids", []),
                        "state": node.get("state"),
                    },
                )
            except (ValueError, KeyError):
                skipped.append(
                    {
                        "node": node.get("id"),
                        "url": safe_url(node.get("url", "")),
                        "reason": "invalid_or_redacted_download_url",
                    }
                )
                continue
            yield item.model_dump()

    if output_file == report_file:
        raise ValueError("Manifest output must differ from discovery report")
    output_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    manifest = export_jsonl(output_file, items())
    skipped_artifact = export_jsonl(output_file.with_name(output_file.name + ".skipped.jsonl"), skipped)
    return {
        "status": "planned",
        "manifest": manifest,
        "source_sha256": source_hash,
        "coverage": "observed_download_nodes",
        "skipped": skipped[:20],
        "skipped_count": len(skipped),
        "skipped_artifact": skipped_artifact,
    }
