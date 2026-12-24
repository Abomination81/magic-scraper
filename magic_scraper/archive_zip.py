"""Bounded, read-only ZIP inventory; member names never become disk paths."""

import fnmatch
import hashlib
import lzma
import re
import stat
import zipfile
import zlib
from .archive_spec import ArchiveProblem
from .dataset_source import bounded_json


def member_chunks(stream):
    while True:
        try:
            raw = stream.read(65536)
        except (OSError, EOFError, zipfile.BadZipFile, zlib.error, lzma.LZMAError) as exc:
            raise ArchiveProblem("invalid_or_unsupported_zip_member") from exc
        if not raw:
            return
        yield raw


class CappedReads:
    def __init__(self, stream, maximum):
        self.stream, self.maximum = stream, maximum

    def read(self, size=-1):
        if size < 0:
            here = self.stream.tell()
            self.stream.seek(0, 2)
            size = self.stream.tell() - here
            self.stream.seek(here)
        if size > self.maximum:
            raise ArchiveProblem("zip_directory_read_budget")
        return self.stream.read(size)

    def __getattr__(self, key):
        return getattr(self.stream, key)


def member_name(name):
    if not name or "\\" in name or "\0" in name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise ArchiveProblem("unsafe_member_name")
    parts = name.rstrip("/").split("/")
    if any(p in {"", ".."} for p in parts):
        raise ArchiveProblem("unsafe_member_name")
    result = "/".join(p for p in parts if p != ".")
    if not result:
        raise ArchiveProblem("unsafe_member_name")
    return result


class ZipBundle:
    def __init__(self, path, request, tick):
        self.path, self.request, self.tick = path, request, tick
        self.stream = self.zip = None
        self.entries = []

    def __enter__(self):
        try:
            self.stream = self.path.open("rb")
            self.zip = zipfile.ZipFile(CappedReads(self.stream, self.request.max_central_directory_bytes))
            infos = self.zip.infolist()
            if len(infos) > self.request.max_members:
                raise ArchiveProblem("archive_member_count_budget")
            seen, expanded = set(), 0
            for ordinal, info in enumerate(infos, 1):
                self.tick()
                name = member_name(info.filename)
                if name in seen or info.orig_filename != info.filename:
                    raise ArchiveProblem("duplicate_or_ambiguous_member")
                seen.add(name)
                expanded += info.file_size
                if expanded > self.request.max_expanded_bytes:
                    raise ArchiveProblem("archive_declared_byte_budget")
                selected = (
                    not info.is_dir()
                    and any(fnmatch.fnmatchcase(name, p) for p in self.request.members)
                    and not any(fnmatch.fnmatchcase(name, p) for p in self.request.exclude_members)
                )
                issue = ""
                if stat.S_ISLNK(info.external_attr >> 16):
                    issue = "symlink_member"
                elif info.flag_bits & 1:
                    issue = "encrypted_member"
                elif info.compress_type not in {
                    zipfile.ZIP_STORED,
                    zipfile.ZIP_DEFLATED,
                    zipfile.ZIP_BZIP2,
                    zipfile.ZIP_LZMA,
                }:
                    issue = "unsupported_member_compression"
                metadata = dict(
                    ordinal=ordinal,
                    name=name,
                    original_name=info.filename,
                    directory=info.is_dir(),
                    selected=selected,
                    declared_bytes=info.file_size,
                    compressed_bytes=info.compress_size,
                    crc32=info.CRC,
                    compression=info.compress_type,
                    flags=info.flag_bits,
                    external_attributes=info.external_attr,
                    internal_attributes=info.internal_attr,
                    create_system=info.create_system,
                    create_version=info.create_version,
                    extract_version=info.extract_version,
                    header_offset=info.header_offset,
                    date_time=list(info.date_time),
                    extra_hex=info.extra.hex(),
                    comment_hex=info.comment.hex(),
                    unsupported_reason=issue,
                )
                try:
                    bounded_json(metadata, self.request.max_metadata_bytes)
                except ValueError as exc:
                    raise ArchiveProblem("archive_metadata_byte_budget") from exc
                self.entries.append((info, metadata))
            self.comment_sha256 = hashlib.sha256(self.zip.comment).hexdigest()
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_):
        if self.zip:
            self.zip.close()
        if self.stream:
            self.stream.close()

    def open(self, info):
        return self.zip.open(info)
