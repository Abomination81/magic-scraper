"""Read-only OOXML package access; no archive paths are extracted to disk."""

import hashlib
import posixpath
import stat
import zipfile
from contextlib import contextmanager
from urllib.parse import unquote, urlsplit
from .spreadsheet_spec import SpreadsheetProblem
from .spreadsheet_xml import document, local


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
            raise SpreadsheetProblem("zip_directory_read_budget")
        return self.stream.read(size)

    def __getattr__(self, key):
        return getattr(self.stream, key)


def part_name(name):
    decoded = unquote(name)
    if (
        not decoded
        or "\\" in decoded
        or "\0" in decoded
        or decoded.startswith("/")
        or any(x in {"", ".", ".."} for x in decoded.rstrip("/").split("/"))
    ):
        raise SpreadsheetProblem("unsafe_or_ambiguous_package_name")
    return decoded.rstrip("/")


def relationship_target(owner, target):
    value = urlsplit(target)
    if (
        value.scheme
        or value.netloc
        or value.query
        or value.fragment
        or "\\" in target
        or "\0" in unquote(target)
    ):
        raise SpreadsheetProblem("invalid_internal_relationship")
    name = (
        posixpath.normpath(posixpath.join(posixpath.dirname(owner), unquote(value.path)))
        if not value.path.startswith("/")
        else posixpath.normpath(unquote(value.path))[1:]
    )
    return part_name(name)


class Archive:
    def __init__(self, path, request, tick):
        self.path, self.request, self.tick = path, request, tick
        self.stream = self.zip = None
        self.parts = {}

    def __enter__(self):
        try:
            self.stream = self.path.open("rb")
            self.zip = zipfile.ZipFile(CappedReads(self.stream, self.request.max_central_directory_bytes))
            entries = self.zip.infolist()
            if len(entries) > self.request.max_parts:
                raise SpreadsheetProblem("zip_part_count_budget")
            expanded = 0
            for entry in entries:
                self.tick()
                name = part_name(entry.filename)
                if entry.orig_filename != entry.filename or name in self.parts:
                    raise SpreadsheetProblem("duplicate_or_ambiguous_package_part")
                if entry.flag_bits & 1 or entry.compress_type not in (
                    zipfile.ZIP_STORED,
                    zipfile.ZIP_DEFLATED,
                ):
                    raise SpreadsheetProblem("encrypted_or_unsupported_zip_part")
                if stat.S_ISLNK(entry.external_attr >> 16):
                    raise SpreadsheetProblem("symlink_package_part")
                if entry.file_size > self.request.max_part_bytes:
                    raise SpreadsheetProblem("zip_part_byte_budget")
                expanded += entry.file_size
                if expanded > self.request.max_expanded_bytes:
                    raise SpreadsheetProblem("zip_expanded_byte_budget")
                self.parts[name] = entry
            return self
        except Exception:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_):
        if self.zip:
            self.zip.close()
        if self.stream:
            self.stream.close()

    @contextmanager
    def open(self, name):
        entry = self.parts.get(name)
        if entry is None or entry.is_dir():
            raise SpreadsheetProblem("missing_package_part:" + name)
        with self.zip.open(entry) as stream:
            yield stream

    def xml(self, name):
        with self.open(name) as stream:
            return document(stream, self.request, self.tick)

    def inventory(self):
        total = 0
        for name, entry in sorted(self.parts.items()):
            if entry.is_dir():
                continue
            hashed, count = hashlib.sha256(), 0
            with self.open(name) as stream:
                while block := stream.read(65536):
                    self.tick()
                    count += len(block)
                    total += len(block)
                    if count > self.request.max_part_bytes or total > self.request.max_expanded_bytes:
                        raise SpreadsheetProblem("zip_expanded_byte_budget")
                    hashed.update(block)
            if count != entry.file_size:
                raise SpreadsheetProblem("zip_part_size_mismatch")
            yield (
                name,
                {
                    "part": name,
                    "archive_name": entry.filename,
                    "bytes": count,
                    "compressed_bytes": entry.compress_size,
                    "crc32": entry.CRC,
                    "sha256": hashed.hexdigest(),
                    "compression": entry.compress_type,
                    "coverage": "original_part_retained_in_acquired_archive",
                },
            )

    def relationships(self, owner):
        name = (
            posixpath.join(posixpath.dirname(owner), "_rels", posixpath.basename(owner) + ".rels")
            if owner
            else "_rels/.rels"
        )
        if name not in self.parts:
            return []
        doc = self.xml(name)
        if local(doc["tag"]) != "Relationships":
            raise SpreadsheetProblem("invalid_relationship_document")
        records, ids = [], set()
        for item in doc["children"]:
            if local(item["tag"]) != "Relationship":
                raise SpreadsheetProblem("unknown_relationship_element")
            value = dict(item["attributes"])
            key = value.get("Id")
            if not key or key in ids or not value.get("Type") or not value.get("Target"):
                raise SpreadsheetProblem("invalid_or_duplicate_relationship")
            ids.add(key)
            if value.get("TargetMode", "Internal") == "External":
                value["external"] = True
            elif value.get("TargetMode", "Internal") == "Internal":
                value["resolved_part"] = relationship_target(owner, value["Target"])
                if value["resolved_part"] not in self.parts:
                    raise SpreadsheetProblem("missing_relationship_target")
            else:
                raise SpreadsheetProblem("unsupported_relationship_mode")
            records.append(value)
        return records
