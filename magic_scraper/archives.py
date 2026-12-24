"""Resumable acquired container members with atomic content-addressed payloads."""

import hashlib
import json
import os
import time
import zipfile
from contextlib import ExitStack
from pathlib import Path
from filelock import FileLock, Timeout as LockTimeout
from .archive_spec import ArchiveProblem, ArchiveRequest, named_archive
from .archive_zip import ZipBundle, member_chunks
from .archive_gzip import extract_gzip, is_gzip_source
from .archive_tar import TarBundle, is_tar_source
from .archive_state import (
    associations,
    files,
    member_id,
    payload_path,
    row_value,
    rows,
    seal,
    sources,
    validate_members,
    verify_payload,
)
from .artifacts import atomic_write
from .batch import no_symlink
from .dataset_source import bounded_json, decode, file_mark
from .file_batch import FileStore, export_jsonl
from .file_source import file_source, source_identity
from .models import utcnow
from .recipes import canonical


class ArchiveJob:
    def __init__(self, request, directory):
        self.request = request
        self.directory = Path(directory).expanduser().absolute()
        self.source = file_source(request.source_dir, request)
        self.store = None
        self.started = self.validation_started = time.monotonic()
        self.added = self.read_bytes = self.replayed = self.archives = 0
        self.attempted = 0
        self.member_replays = self.replay_bytes = 0
        self.disk_bytes = 0
        self.tar_scan_bytes = self.tar_scan_replay_bytes = 0
        self.reason = ""

    def tick(self, validation=False):
        if time.monotonic() - (self.validation_started if validation else self.started) > (
            self.request.max_validation_seconds if validation else self.request.max_seconds
        ):
            if validation:
                raise ValueError("Archive validation time bound exceeded")
            raise ArchiveProblem("archive_time_budget")

    def initialize(self):
        db, req = self.store.db, self.request
        db.executescript("""
        CREATE TABLE IF NOT EXISTS sources(id TEXT PRIMARY KEY,body TEXT NOT NULL,seal TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS archives(source TEXT PRIMARY KEY REFERENCES sources(id),inventoried INTEGER NOT NULL DEFAULT 0,member_count INTEGER NOT NULL DEFAULT 0,comment_hash TEXT NOT NULL DEFAULT '',issue TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS members(id TEXT PRIMARY KEY,source TEXT NOT NULL REFERENCES archives(source),ordinal INTEGER NOT NULL,body TEXT NOT NULL,status TEXT NOT NULL,sha TEXT NOT NULL DEFAULT '',bytes INTEGER NOT NULL DEFAULT 0,reason TEXT NOT NULL DEFAULT '',seal TEXT NOT NULL,UNIQUE(source,ordinal));
        CREATE INDEX IF NOT EXISTS archive_member_status ON members(status,source,ordinal);
        CREATE INDEX IF NOT EXISTS archive_payload ON members(sha) WHERE status='complete';
        """)
        if req.tar is not None:
            db.execute(
                "CREATE INDEX IF NOT EXISTS archive_member_name ON members(source,json_extract(body,'$.name'),ordinal)"
            )
        identity = dict(codec=1, source_dir=str(self.source.path), request=req.identity())
        existing = self.store.get("identity")
        if db.execute(
            "SELECT 1 FROM sources WHERE length(CAST(body AS BLOB))>? LIMIT 1",
            (req.max_metadata_bytes,),
        ).fetchone():
            raise ValueError("Archive source metadata exceeds bound")
        if existing and existing != identity:
            raise ValueError("Archive source/selection contract changed; use a new output directory")
        self.source.open()
        self.source.prepare()
        count = selected = 0
        with db:
            for value in self.source.files(observed_type=True):
                self.tick(True)
                count += 1
                eligible, named = self.source.selection(
                    value["id"], req.include, req.exclude, suffix=".zip", url_names=True
                )
                value["selected"] = eligible and (
                    named
                    or named_archive(
                        value["name"],
                        value["item"].get("content_type") or value.get("observed_content_type", ""),
                        req.gzip,
                        req.tar,
                    )
                    or is_gzip_source(self, value)
                    or is_tar_source(self, value)
                    or req.include != ["*"]
                )
                value["file_mark"] = value.pop("mark")
                selected += value["selected"]
                body = bounded_json(value, req.max_metadata_bytes)
                hashed = source_identity(value)
                if existing:
                    if db.execute("SELECT body,seal FROM sources WHERE id=?", (value["id"],)).fetchone() != (
                        body,
                        hashed,
                    ):
                        raise ValueError("Acquired archive source changed")
                else:
                    db.execute("INSERT INTO sources VALUES(?,?,?)", (value["id"], body, hashed))
                    if value["selected"]:
                        db.execute("INSERT INTO archives(source) VALUES(?)", (value["id"],))
            if (
                db.execute("SELECT count(*) FROM sources").fetchone()[0] != count
                or db.execute("SELECT count(*) FROM archives").fetchone()[0] != selected
            ):
                raise ValueError("Archive source inventory changed")
            if not selected:
                raise ValueError(
                    "No selected acquired archives"
                    if req.gzip is not None or req.tar is not None
                    else "No selected acquired ZIP archives"
                )
            parent = self.source.report["artifacts"]["associations"]
            if existing and self.store.get("source_associations") != parent:
                raise ValueError("Archive parent associations changed")
            self.store.set("identity", identity)
            self.store.set("source_associations", parent)
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Archive checkpoint references corrupt")
        for key, body, hashed in db.execute("SELECT id,body,seal FROM sources"):
            value = decode(body)
            if (
                value["id"] != key
                or source_identity(value) != hashed
                or bool(db.execute("SELECT 1 FROM archives WHERE source=?", (key,)).fetchone())
                != value["selected"]
            ):
                raise ValueError("Archive source seal or selection corrupt")
        validate_members(db, req, lambda: self.tick(True))
        self.stored_members, self.inventory_bytes = db.execute(
            "SELECT count(*),coalesce(sum(length(CAST(body AS BLOB))),0) FROM members"
        ).fetchone()
        if self.stored_members > req.max_total_members or self.inventory_bytes > req.max_inventory_bytes:
            raise ValueError("Existing archive inventory exceeds bounds")
        for sha, size in db.execute(
            "SELECT sha,max(bytes) FROM members WHERE status='complete' GROUP BY sha"
        ):
            verify_payload(payload_path(self.directory, sha), sha, size, lambda: self.tick(True))
        for name in ("payloads", "staging"):
            path = self.directory / name
            no_symlink(path)
            path.mkdir(exist_ok=True, mode=0o700)
            for item in path.iterdir():
                self.tick(True)
                no_symlink(item)
                if not item.is_file() or item.suffix != (".bin" if name == "payloads" else ".part"):
                    raise ValueError("Unexpected archive storage entry")
                payload_path(self.directory, item.stem)
                if name == "staging":
                    item.unlink()
                else:
                    self.disk_bytes += item.stat().st_size
        if self.disk_bytes > req.max_output_bytes:
            raise ValueError("Existing archive payload storage exceeds output limit")

    def save_member(self, value):
        db = self.store.db
        db.execute(
            "UPDATE members SET status=?,sha=?,bytes=?,reason=?,seal=? WHERE id=?",
            (value["status"], value["sha256"], value["bytes"], value["reason"], seal(value), value["id"]),
        )

    def inventory(self, key, bundle):
        db = self.store.db
        old = db.execute(
            "SELECT inventoried,member_count,comment_hash FROM archives WHERE source=?", (key,)
        ).fetchone()
        if old[0]:
            if old[1:] != (len(bundle.entries), bundle.comment_sha256):
                raise ValueError("Archive directory inventory changed")
            saved = iter(db.execute("SELECT body FROM members WHERE source=? ORDER BY ordinal", (key,)))
            for _, entry in bundle.entries:
                if next(saved, None) != (bounded_json(entry, self.request.max_metadata_bytes),):
                    raise ValueError("Archive member metadata changed against original source")
            if next(saved, None) is not None:
                raise ValueError("Archive checkpoint has extra members")
            self.replayed += len(bundle.entries)
        else:
            if db.execute("SELECT 1 FROM members WHERE source=? LIMIT 1", (key,)).fetchone():
                raise ValueError("Archive inventory was not committed atomically")
            added_bytes = 0
            if self.stored_members + len(bundle.entries) > self.request.max_total_members:
                raise ArchiveProblem("archive_total_member_budget")
            with db:
                for _, entry in bundle.entries:
                    self.tick()
                    key_id = member_id(key, entry)
                    raw = bounded_json(entry, self.request.max_metadata_bytes)
                    added_bytes += len(raw.encode())
                    if self.inventory_bytes + added_bytes > self.request.max_inventory_bytes:
                        raise ArchiveProblem("archive_inventory_byte_budget")
                    value = dict(
                        id=key_id,
                        source=key,
                        ordinal=entry["ordinal"],
                        entry=entry,
                        status="pending" if entry["selected"] else "skipped",
                        sha256="",
                        bytes=0,
                        reason="",
                    )
                    db.execute(
                        "INSERT INTO members VALUES(?,?,?,?,?,?,?,?,?)",
                        (
                            key_id,
                            key,
                            entry["ordinal"],
                            raw,
                            value["status"],
                            "",
                            0,
                            "",
                            seal(value),
                        ),
                    )
                db.execute(
                    "UPDATE archives SET inventoried=1,member_count=?,comment_hash=? WHERE source=?",
                    (len(bundle.entries), bundle.comment_sha256, key),
                )
            self.stored_members += len(bundle.entries)
            self.inventory_bytes += added_bytes

    def extract_member(self, bundle, info, value):
        req = self.request
        entry = value["entry"]
        if entry["unsupported_reason"]:
            raise ArchiveProblem(entry["unsupported_reason"])
        if entry["declared_bytes"] > req.max_member_bytes:
            raise ArchiveProblem("archive_member_byte_budget")
        if entry["declared_bytes"] > max(1, entry["compressed_bytes"]) * req.max_compression_ratio:
            raise ArchiveProblem("archive_compression_ratio_budget")
        stage = self.directory / "staging" / (value["id"] + ".part")
        no_symlink(stage)
        size = 0
        hashed = hashlib.sha256()
        writable = True
        try:
            with stage.open("xb") as target, bundle.open(info) as source:
                os.chmod(stage, 0o600)
                for raw in member_chunks(source):
                    self.tick()
                    size += len(raw)
                    self.read_bytes += len(raw)
                    if size > req.max_member_bytes:
                        raise ArchiveProblem("archive_member_byte_budget")
                    if self.read_bytes > req.max_expanded_bytes_per_run:
                        raise ArchiveProblem("archive_run_byte_budget")
                    if self.disk_bytes + size > req.max_output_bytes:
                        writable = False
                    if writable:
                        target.write(raw)
                    hashed.update(raw)
                if size != info.file_size:
                    raise ArchiveProblem("archive_member_size_mismatch")
                target.flush()
                os.fsync(target.fileno())
            sha = hashed.hexdigest()
            if entry.get("format") == "tar" and sha != entry["tar"]["payload_sha256"]:
                raise ArchiveProblem("tar_member_sha256_mismatch")
            dest = payload_path(self.directory, sha)
            if dest.exists():
                verify_payload(dest, sha, size, self.tick)
            else:
                if not writable:
                    raise ArchiveProblem("archive_output_byte_budget")
                os.replace(stage, dest)
                self.disk_bytes += size
                fd = os.open(dest.parent, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            value.update(status="complete", sha256=sha, bytes=size, reason="")
            with self.store.db:
                self.save_member(value)
            self.added += 1
        finally:
            stage.unlink(missing_ok=True)

    def extract_archive(self, source):
        db, req, key = self.store.db, self.request, source["id"]
        path = Path(source["file"])
        if list(file_mark(path)) != source["file_mark"]:
            raise ValueError("Archive source changed after validation")
        with db:
            db.execute("UPDATE archives SET issue='' WHERE source=?", (key,))
        try:
            if is_gzip_source(self, source):
                extract_gzip(self, source)
                if list(file_mark(path)) != source["file_mark"]:
                    raise ValueError("Archive source changed during extraction")
                return
            container = (
                TarBundle(self, source) if is_tar_source(self, source) else ZipBundle(path, req, self.tick)
            )
            with container as bundle:
                self.inventory(key, bundle)
                saved = iter(
                    db.execute(
                        "SELECT id,source,ordinal,body,status,sha,bytes,reason FROM members WHERE source=? ORDER BY ordinal",
                        (key,),
                    )
                )
                for info, _ in bundle.entries:
                    self.tick()
                    value = row_value(next(saved))
                    if value["status"] == "complete":
                        hashed, size = hashlib.sha256(), 0
                        with bundle.open(info) as stream:
                            for raw in member_chunks(stream):
                                self.tick(True)
                                hashed.update(raw)
                                size += len(raw)
                                self.replay_bytes += len(raw)
                        if size != value["bytes"] or hashed.hexdigest() != value["sha256"]:
                            raise ValueError("Committed archive member differs from original container")
                        self.member_replays += 1
                        continue
                    if value["status"] == "skipped":
                        continue
                    if value["status"] == "failed" and not req.retry_failed:
                        continue
                    if self.attempted >= req.max_members_per_run:
                        raise ArchiveProblem("archive_member_budget")
                    self.attempted += 1
                    try:
                        self.extract_member(bundle, info, value)
                    except (
                        ArchiveProblem,
                        zipfile.BadZipFile,
                        NotImplementedError,
                        RuntimeError,
                        EOFError,
                    ) as exc:
                        reason = (
                            str(exc)
                            if isinstance(exc, ArchiveProblem)
                            else "invalid_or_unsupported_zip_member"
                        )
                        budget = reason.endswith("_budget")
                        value.update(
                            status="pending" if budget else "failed", sha256="", bytes=0, reason=reason
                        )
                        with db:
                            self.save_member(value)
                        if budget:
                            raise ArchiveProblem(reason) from exc
                if next(saved, None) is not None:
                    raise ValueError("Archive member cursor changed")
        except (ArchiveProblem, zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError) as exc:
            reason = str(exc) if isinstance(exc, ArchiveProblem) else "invalid_or_unsupported_zip"
            with db:
                db.execute("UPDATE archives SET issue=? WHERE source=?", (reason, key))
            self.reason = self.reason or reason
            if reason in {
                "archive_member_budget",
                "archive_run_byte_budget",
                "archive_output_byte_budget",
                "archive_time_budget",
                "tar_scan_byte_budget",
            }:
                raise ArchiveProblem(reason) from exc
        if list(file_mark(path)) != source["file_mark"]:
            raise ValueError("Archive source changed during extraction")

    def extract(self):
        self.started = time.monotonic()
        for value in sources(self.store.db):
            if not value["selected"]:
                continue
            inventoried, issue, pending = self.store.db.execute(
                "SELECT inventoried,issue,EXISTS(SELECT 1 FROM members WHERE source=archives.source "
                "AND (status='pending' OR (status='failed' AND ?))) FROM archives WHERE source=?",
                (self.request.retry_failed, value["id"]),
            ).fetchone()
            if issue and not issue.endswith("_budget") and not self.request.retry_failed:
                self.reason = self.reason or issue
                continue
            # Replaying completed archives verifies integrity, but must not starve new work.
            if not inventoried or pending:
                if self.archives >= self.request.max_archives_per_run:
                    self.reason = self.reason or "archive_run_count_budget"
                    break
                self.archives += 1
            try:
                self.extract_archive(value)
            except ArchiveProblem:
                break

    def report(self):
        db = self.store.db
        self.source.prepare()
        for value in sources(db):
            if list(file_mark(Path(value["file"]))) != value["file_mark"]:
                raise ValueError("Archive source changed during run")
        states = dict(db.execute("SELECT status,count(*) FROM members GROUP BY status"))
        inventory = db.execute(
            "SELECT count(*),coalesce(sum(inventoried),0),coalesce(sum(issue!=''),0) FROM archives"
        ).fetchone()
        selected = sum(states.get(k, 0) for k in ("complete", "pending", "failed"))
        if self.request.require_members and not selected:
            self.reason = self.reason or "no_selected_members"
        if states.get("failed"):
            self.reason = self.reason or "selected_members_unresolved"
        accepted = (
            inventory[0] == inventory[1]
            and not inventory[2]
            and not states.get("pending")
            and not states.get("failed")
            and not self.reason
        )
        artifacts = {}
        for name, values in [
            ("members", rows(db)),
            ("files", files(db, self.directory)),
            ("associations", associations(db, self.directory)),
            ("sources", sources(db)),
            ("source_associations", self.source.associations()),
        ]:
            filename = "source-associations" if name == "source_associations" else name
            artifacts[name] = export_jsonl(self.directory / (filename + ".jsonl"), values)
        artifacts["checkpoint"] = str(self.directory / "archive.sqlite3")
        result = dict(
            schema_version=1,
            status="complete" if accepted else "partial",
            accepted=accepted,
            reason=self.reason,
            archives=inventory[0],
            inventoried_archives=inventory[1],
            archive_issues=inventory[2],
            members=sum(states.values()),
            inventory_bytes=self.inventory_bytes,
            selected_members=selected,
            states=states,
            unique_payloads=artifacts["files"]["rows"],
            payload_storage_bytes=self.disk_bytes,
            members_added_this_run=self.added,
            members_attempted_this_run=self.attempted,
            archives_attempted_this_run=self.archives,
            member_metadata_replayed_this_run=self.replayed,
            members_replayed_this_run=self.member_replays,
            member_bytes_replayed_this_run=self.replay_bytes,
            expanded_bytes_read_this_run=self.read_bytes,
            coverage=(
                "selected_zip_and_gzip_members; originals_and_verified_member_metadata_retained"
                if self.request.gzip is not None
                else "selected_zip_members; originals_and_all_member_metadata_retained"
            ),
            artifacts=artifacts,
            updated_at=utcnow(),
        )
        if self.request.tar is not None:
            result.update(
                tar_bytes_scanned_this_run=self.tar_scan_bytes,
                tar_scan_bytes_replayed_this_run=self.tar_scan_replay_bytes,
                coverage="selected_container_members; original_bytes_and_verified_metadata_retained",
            )
        atomic_write(self.directory / "report.json", json.dumps(result, indent=2))
        with db:
            self.store.set("report", result)
        atomic_write(
            self.directory / "archive-files.json", canonical(dict(schema_version=1, kind="archive_files"))
        )
        return result

    def run(self):
        no_symlink(self.directory)
        if self.directory == self.source.path or self.directory in self.source.path.parents:
            raise ValueError("Archive output must not replace its source")
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        source_lock = self.source.path / (
            "ui.lock" if (self.source.path / "ui.sqlite3").exists() else "files.lock"
        )
        try:
            with ExitStack() as stack:
                for path in sorted((self.directory / "files.lock", source_lock)):
                    no_symlink(path)
                    stack.enter_context(FileLock(path, timeout=0))
                if not (self.directory / "archive.sqlite3").exists() and any(
                    p.name != "files.lock" for p in self.directory.iterdir()
                ):
                    raise ValueError("Choose an empty archive output directory")
                for name in ("report.json", "archive-files.json"):
                    no_symlink(self.directory / name)
                self.store = FileStore(self.directory, "archive")
                self.initialize()
                self.extract()
                return self.report()
        except LockTimeout:
            return dict(status="busy", accepted=False, reason="Source or archive extraction is in use")
        finally:
            if self.store:
                self.store.close()
            self.source.close()


def extract_archives(request: ArchiveRequest, output):
    return ArchiveJob(request, output).run()
