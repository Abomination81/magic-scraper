"""Disk-indexed TAR verification before content-addressed member extraction."""

import fnmatch
import hashlib
import os
import sqlite3
import tarfile
from pathlib import Path
from types import SimpleNamespace

from .archive_spec import ArchiveProblem
from .batch import no_symlink
from .batch_spec import digest
from .dataset_source import bounded_json, decode
from .recipes import canonical
from .tar_metadata import EXTENSIONS, REGULAR, SPECIAL, Extensions, parse_header
from .tar_spec import named_tar, selected_tar

CHUNK = 65536


def is_tar_source(job, source):
    if job.request.tar is None:
        return False
    content_type = source["item"].get("content_type") or source.get("observed_content_type", "")
    if named_tar(source["name"], content_type) or any(
        named_tar(name)
        for name in job.source.selected_names(
            source["id"], job.request.include, job.request.exclude, url_names=True
        )
    ):
        return True
    with Path(source["file"]).open("rb") as stream:
        return selected_tar(job.request.tar, "", magic=stream.read(512))


class Member:
    def __init__(self, path, info):
        self.path, self.info, self.stream = path, info, None
        self.left = info.file_size

    def __enter__(self):
        self.stream = self.path.open("rb")
        self.stream.seek(self.info.offset_data)
        return self

    def read(self, size):
        if not 0 <= size <= CHUNK:
            raise ValueError("TAR member read exceeds chunk bound")
        if not self.left:
            return b""
        try:
            raw = self.stream.read(min(size, self.left))
        except OSError as exc:
            raise ArchiveProblem("tar_member_read_error") from exc
        if not raw:
            raise ArchiveProblem("truncated_tar_member")
        self.left -= len(raw)
        return raw

    def __exit__(self, *_):
        if self.stream:
            self.stream.close()


class Entries:
    def __init__(self, bundle):
        self.bundle = bundle

    def __len__(self):
        return self.bundle.count

    def __iter__(self):
        b = self.bundle
        for (body,) in b.index.execute("SELECT body FROM entries ORDER BY ordinal"):
            entry = decode(body)
            entry["tar"]["container"] = b.receipt
            try:
                bounded_json(entry, b.request.max_metadata_bytes)
            except ValueError as exc:
                raise ArchiveProblem("tar_member_metadata_budget") from exc
            yield (
                SimpleNamespace(file_size=entry["declared_bytes"], offset_data=entry["tar"]["data_offset"]),
                entry,
            )


class TarBundle:
    def __init__(self, job, source):
        self.job, self.source, self.request = job, source, job.request
        self.options = self.request.tar
        self.path = Path(source["file"])
        self.scratch = job.directory / "staging" / (digest("tar-index:" + source["id"]) + ".part")
        self.index = self.stream = None
        self.count = self.headers = self.extension_bytes = self.extension_count = 0
        self.position = self.payload_bytes = self.padding_bytes = self.inventory_bytes = 0
        self.hashed = hashlib.sha256()
        self.replay = bool(
            job.store.db.execute(
                "SELECT inventoried FROM archives WHERE source=?", (source["id"],)
            ).fetchone()[0]
        )
        self.extensions = Extensions(self.request)
        self.entries = Entries(self)

    def tick(self):
        self.job.tick(self.replay)

    def read(self, size):
        if not 0 <= size <= CHUNK:
            raise ValueError("TAR scan read exceeds chunk bound")
        self.tick()
        raw = self.stream.read(size)
        self.position += len(raw)
        self.hashed.update(raw)
        if self.replay:
            self.job.tar_scan_replay_bytes += len(raw)
        else:
            self.job.tar_scan_bytes += len(raw)
            if self.job.tar_scan_bytes > self.options.max_scan_bytes_per_run:
                raise ArchiveProblem("tar_scan_byte_budget")
        return raw

    def exact(self, size):
        parts, left = [], size
        while left:
            raw = self.read(min(left, CHUNK))
            if not raw:
                raise ArchiveProblem("truncated_tar")
            parts.append(raw)
            left -= len(raw)
        return b"".join(parts)

    def padding(self, size):
        raw = self.exact((-size) % 512)
        self.padding_bytes += len(raw)
        if self.options.require_zero_member_padding and raw.strip(b"\0"):
            raise ArchiveProblem("tar_nonzero_member_padding")
        return hashlib.sha256(raw).hexdigest()

    def add(self, entry):
        if self.count >= self.request.max_members:
            raise ArchiveProblem("archive_member_count_budget")
        if (
            self.options.duplicate_names == "reject"
            and self.index.execute("SELECT 1 FROM entries WHERE name=? LIMIT 1", (entry["name"],)).fetchone()
        ):
            raise ArchiveProblem("duplicate_or_ambiguous_member")
        try:
            raw = bounded_json(entry, self.request.max_metadata_bytes)
        except ValueError as exc:
            raise ArchiveProblem("tar_member_metadata_budget") from exc
        self.inventory_bytes += len(raw.encode())
        if self.inventory_bytes > self.request.max_inventory_bytes:
            raise ArchiveProblem("archive_inventory_byte_budget")
        try:
            self.index.execute("INSERT INTO entries VALUES(?,?,?)", (entry["ordinal"], entry["name"], raw))
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode == sqlite3.SQLITE_FULL:
                raise ArchiveProblem("tar_index_storage_budget") from exc
            raise
        self.count += 1

    def scan(self):
        while True:
            start = self.position
            raw_header = self.exact(512)
            if raw_header == bytes(512):
                if self.extensions.pending:
                    raise ArchiveProblem("orphan_tar_extension")
                if self.exact(512) != bytes(512):
                    raise ArchiveProblem("tar_second_terminator_missing")
                tail = 0
                while raw := self.read(CHUNK):
                    tail += len(raw)
                    if tail > self.options.max_tail_bytes:
                        raise ArchiveProblem("tar_tail_byte_budget")
                    if raw.strip(b"\0"):
                        raise ArchiveProblem("tar_nonzero_trailing_data")
                if self.position % 512:
                    raise ArchiveProblem("tar_trailing_alignment")
                self.receipt = dict(
                    bytes=self.position,
                    sha256=self.hashed.hexdigest(),
                    headers=self.headers,
                    members=self.count,
                    extensions=self.extension_count,
                    extension_bytes=self.extension_bytes,
                    member_payload_bytes=self.payload_bytes,
                    padding_bytes=self.padding_bytes,
                    termination_offset=start,
                    terminator_bytes=1024,
                    zero_tail_bytes=tail,
                    policy=self.options.identity(),
                )
                if self.position != self.source["bytes"] or self.receipt["sha256"] != self.source["sha256"]:
                    raise ValueError("TAR source changed during structural scan")
                self.comment_sha256 = digest(canonical(self.receipt))
                return
            self.headers += 1
            if self.headers > self.options.max_headers:
                raise ArchiveProblem("tar_header_count_budget")
            info, original = parse_header(raw_header, self.options)
            if info.type in EXTENSIONS:
                if info.size > self.options.max_extension_bytes:
                    raise ArchiveProblem("tar_extension_byte_budget")
                self.extension_bytes += info.size
                if self.extension_bytes > self.options.max_total_extension_bytes:
                    raise ArchiveProblem("tar_total_extension_byte_budget")
                if info.size > self.source["bytes"] - self.position:
                    raise ArchiveProblem("truncated_tar_extension")
                body = self.exact(info.size)
                self.padding(info.size)
                self.extensions.add(start, raw_header, info, body)
                self.extension_count += 1
                continue
            name, original, size, directory, extra = self.extensions.effective(info, original)
            if info.type in {*SPECIAL, tarfile.DIRTYPE} and size:
                raise ArchiveProblem("unsupported_tar_nonfile_payload")
            if size > self.source["bytes"] - self.position:
                raise ArchiveProblem("truncated_tar_member")
            self.payload_bytes += size
            if self.payload_bytes > self.request.max_expanded_bytes:
                raise ArchiveProblem("archive_declared_byte_budget")
            selected = (
                not directory
                and any(fnmatch.fnmatchcase(name, p) for p in self.request.members)
                and not any(fnmatch.fnmatchcase(name, p) for p in self.request.exclude_members)
            )
            issue = (
                ""
                if directory or info.type in REGULAR
                else SPECIAL.get(info.type, "unsupported_tar_member_type")
            )
            data_offset, left, hashed = self.position, size, hashlib.sha256()
            while left:
                raw = self.read(min(CHUNK, left))
                if not raw:
                    raise ArchiveProblem("truncated_tar_member")
                hashed.update(raw)
                left -= len(raw)
            pad_hash = self.padding(size)
            extra.update(
                header_offset=start,
                data_offset=data_offset,
                data_end=data_offset + size,
                padded_end=self.position,
                physical_header_ordinal=self.headers,
                header_hex=raw_header.hex(),
                header_sha256=hashlib.sha256(raw_header).hexdigest(),
                type=info.type.hex(),
                header_name=info.name,
                header_size=info.size,
                checksum=info.chksum,
                mode=info.mode,
                uid=info.uid,
                gid=info.gid,
                mtime=info.mtime,
                uname=info.uname,
                gname=info.gname,
                header_linkname=info.linkname,
                devmajor=info.devmajor,
                devminor=info.devminor,
                payload_sha256=hashed.hexdigest(),
                padding_sha256=pad_hash,
            )
            self.add(
                dict(
                    format="tar",
                    ordinal=self.count + 1,
                    name=name,
                    original_name=original,
                    directory=directory,
                    selected=selected,
                    declared_bytes=size,
                    compressed_bytes=size,
                    size_basis="verified_tar_header_and_pax",
                    unsupported_reason=issue,
                    tar=extra,
                )
            )

    def __enter__(self):
        try:
            no_symlink(self.scratch)
            with self.scratch.open("xb"):
                os.chmod(self.scratch, 0o600)
            self.index = sqlite3.connect(self.scratch)
            self.index.execute(
                "PRAGMA journal_mode=OFF"
            )  # Disposable index; rebuilt from verified source after a crash.
            self.index.execute("PRAGMA cache_size=-2048")
            self.index.execute("PRAGMA temp_store=FILE")
            self.index.execute(f"PRAGMA max_page_count={self.options.max_index_bytes // 4096}")
            self.index.executescript(
                "CREATE TABLE entries(ordinal INTEGER PRIMARY KEY,name TEXT NOT NULL,body TEXT NOT NULL); CREATE INDEX entry_name ON entries(name);"
            )
            self.stream = self.path.open("rb")
            self.scan()
            self.index.commit()
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_):
        if self.stream:
            self.stream.close()
        if self.index:
            self.index.close()
        self.scratch.unlink(missing_ok=True)

    def open(self, info):
        return Member(self.path, info)
