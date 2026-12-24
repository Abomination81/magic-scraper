"""Validate TAR inventories against bounded original header and extension bytes."""

import fnmatch
import hashlib
import tarfile
from pathlib import Path
from types import SimpleNamespace

from .archive_spec import ArchiveProblem
from .batch import no_symlink
from .dataset_source import decode
from .file_source import source_identity
from .gzip_state import integer, sha
from .tar_metadata import EXTENSIONS, REGULAR, SPECIAL, Extensions, parse_header
from .tar_spec import TarOptions


class TarValidation:
    def __init__(self, db, limits, tick):
        self.db, self.limits, self.tick = db, limits, tick
        self.key = self.stream = None

    def __enter__(self):
        return self

    def __exit__(self, kind, *_):
        try:
            if kind is None:
                self.finish()
        finally:
            if self.stream:
                self.stream.close()

    def compare(self, offset, raw):
        if not integer(offset) or offset + len(raw) > self.source["bytes"]:
            raise ValueError("TAR receipt position exceeds original source")
        self.stream.seek(offset)
        for position in range(0, len(raw), 65536):
            self.tick()
            part = raw[position : position + 65536]
            if self.stream.read(len(part)) != part:
                raise ValueError("TAR header or extension differs from original source")

    def padding(self, offset, size):
        count = (-size) % 512
        self.stream.seek(offset + size)
        raw = self.stream.read(count)
        if len(raw) != count or self.options.require_zero_member_padding and raw.strip(b"\0"):
            raise ValueError("TAR source padding differs from its policy")
        self.padding_bytes += count
        return hashlib.sha256(raw).hexdigest()

    def start(self, value):
        self.key = value["source"]
        row = self.db.execute(
            "SELECT substr(CAST(body AS BLOB),1,?),seal FROM sources WHERE id=?",
            (self.limits.max_metadata_bytes + 1, self.key),
        ).fetchone()
        if row is None or len(row[0]) > self.limits.max_metadata_bytes:
            raise ValueError("TAR original source metadata is missing or exceeds bound")
        self.source = decode(row[0])
        if self.source["id"] != self.key or source_identity(self.source) != row[1]:
            raise ValueError("TAR original source seal corrupt")
        self.receipt = value["entry"]["tar"]["container"]
        r = self.receipt
        if any(
            not integer(r[k])
            for k in (
                "bytes",
                "headers",
                "members",
                "extensions",
                "extension_bytes",
                "member_payload_bytes",
                "padding_bytes",
                "termination_offset",
                "terminator_bytes",
                "zero_tail_bytes",
            )
        ):
            raise ValueError("TAR container counters corrupt")
        if (
            r["bytes"] != self.source["bytes"]
            or r["sha256"] != self.source["sha256"]
            or r["terminator_bytes"] != 1024
            or r["headers"] != r["members"] + r["extensions"]
            or r["termination_offset"] + 1024 + r["zero_tail_bytes"] != r["bytes"]
            or r["bytes"] % 512
            or r["termination_offset"] % 512
            or r["headers"] * 512 + r["extension_bytes"] + r["member_payload_bytes"] + r["padding_bytes"]
            != r["termination_offset"]
        ):
            raise ValueError("TAR container totals corrupt")
        options = getattr(self.limits, "tar", None)
        if options is None:
            options = TarOptions(
                **r["policy"],
                max_headers=10000000,
                max_extension_bytes=20000000,
                max_total_extension_bytes=1024**3,
                max_pending_extensions=100000,
                max_pax_fields=1000000,
                max_tail_bytes=1024**3,
            )
        if (
            options.identity() != r["policy"]
            or r["headers"] > options.max_headers
            or r["extension_bytes"] > options.max_total_extension_bytes
            or r["zero_tail_bytes"] > options.max_tail_bytes
        ):
            raise ValueError("TAR container exceeds configured policy")
        self.options = options
        self.extensions = Extensions(
            SimpleNamespace(tar=options, max_metadata_bytes=self.limits.max_metadata_bytes)
        )
        self.position = self.count = self.headers = self.extension_bytes = self.extension_count = 0
        self.payload_bytes = self.padding_bytes = 0
        path = Path(self.source["file"])
        no_symlink(path)
        self.stream = path.open("rb")

    def finish(self):
        if self.key is None:
            return
        r = self.receipt
        expected = (
            r["members"],
            r["headers"],
            r["extensions"],
            r["extension_bytes"],
            r["member_payload_bytes"],
            r["padding_bytes"],
            r["termination_offset"],
        )
        if (
            self.count,
            self.headers,
            self.extension_count,
            self.extension_bytes,
            self.payload_bytes,
            self.padding_bytes,
            self.position,
        ) != expected:
            raise ValueError("TAR member inventory is incomplete or its totals changed")
        self.stream.seek(self.position)
        left = 1024 + r["zero_tail_bytes"]
        while left:
            self.tick()
            raw = self.stream.read(min(left, 65536))
            if not raw or raw.strip(b"\0"):
                raise ValueError("TAR source termination changed")
            left -= len(raw)
        if self.stream.read(1):
            raise ValueError("TAR source has extra trailing data")
        self.stream.close()
        self.key = self.stream = None

    def inspect(self, value):
        try:
            self._inspect(value)
        except (KeyError, TypeError, IndexError, ArchiveProblem) as exc:
            raise ValueError("TAR member provenance corrupt") from exc

    def _inspect(self, value):
        entry = value["entry"]
        if self.key is not None and self.key != value["source"]:
            self.finish()
        if entry.get("format") != "tar":
            if self.key is not None:
                raise ValueError("TAR source has inconsistent member formats")
            return
        if self.key is None:
            self.start(value)
        t = entry["tar"]
        if t["container"] != self.receipt:
            raise ValueError("TAR member container receipts disagree")
        for ext in t["extensions"]:
            self.tick()
            if ext["offset"] != self.position or len(ext["header_hex"]) != 1024:
                raise ValueError("TAR extension position corrupt")
            header = bytes.fromhex(ext["header_hex"])
            info, _ = parse_header(header, self.options)
            if (
                info.type not in EXTENSIONS
                or ext["type"] != info.type.hex()
                or info.size > self.options.max_extension_bytes
                or len(ext["body_hex"]) != info.size * 2
            ):
                raise ValueError("TAR extension type or size corrupt")
            body = bytes.fromhex(ext["body_hex"])
            if (
                hashlib.sha256(header).hexdigest() != ext["header_sha256"]
                or hashlib.sha256(body).hexdigest() != ext["body_sha256"]
            ):
                raise ValueError("TAR extension hash corrupt")
            self.compare(self.position, header)
            self.compare(self.position + 512, body)
            self.padding(self.position + 512, len(body))
            self.extensions.add(self.position, header, info, body)
            self.position += 512 + ((len(body) + 511) // 512) * 512
            self.headers += 1
            self.extension_count += 1
            self.extension_bytes += len(body)
        if len(t["header_hex"]) != 1024 or t["header_offset"] != self.position:
            raise ValueError("TAR member header position corrupt")
        raw = bytes.fromhex(t["header_hex"])
        self.compare(self.position, raw)
        info, original = parse_header(raw, self.options)
        if info.type in EXTENSIONS:
            raise ValueError("TAR extension was inventoried as a file")
        name, original, size, directory, extra = self.extensions.effective(info, original)
        if info.type in {*SPECIAL, tarfile.DIRTYPE} and size:
            raise ValueError("TAR special entry has an unsupported payload")
        if getattr(self.limits, "tar", None) is not None:
            selected = (
                not directory
                and any(fnmatch.fnmatchcase(name, p) for p in self.limits.members)
                and not any(fnmatch.fnmatchcase(name, p) for p in self.limits.exclude_members)
            )
            if entry["selected"] is not selected:
                raise ValueError("TAR member selection changed")
        self.headers += 1
        self.count += 1
        if (
            self.options.duplicate_names == "reject"
            and self.db.execute(
                "SELECT 1 FROM members WHERE source=? AND ordinal<? AND json_extract(body,'$.name')=? LIMIT 1",
                (value["source"], value["ordinal"], name),
            ).fetchone()
        ):
            raise ValueError("TAR duplicate member violates policy")
        issue = (
            "" if directory or info.type in REGULAR else SPECIAL.get(info.type, "unsupported_tar_member_type")
        )
        expected = dict(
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
            header_sha256=hashlib.sha256(raw).hexdigest(),
            type=info.type.hex(),
            physical_header_ordinal=self.headers,
            data_offset=self.position + 512,
            data_end=self.position + 512 + size,
            padded_end=self.position + 512 + ((size + 511) // 512) * 512,
            **extra,
        )
        if (
            any(t[k] != v for k, v in expected.items())
            or entry["ordinal"] != self.count
            or entry["name"] != name
            or entry["original_name"] != original
            or entry["directory"] is not directory
            or type(entry["selected"]) is not bool
            or entry["declared_bytes"] != size
            or entry["compressed_bytes"] != size
            or entry["size_basis"] != "verified_tar_header_and_pax"
            or entry["unsupported_reason"] != issue
            or directory
            and entry["selected"]
            or not sha(t["payload_sha256"])
            or value["status"] == "complete"
            and (issue or value["sha256"] != t["payload_sha256"])
        ):
            raise ValueError("TAR member header interpretation corrupt")
        if expected["padded_end"] > self.receipt["termination_offset"]:
            raise ValueError("TAR member exceeds container boundary")
        if t["padding_sha256"] != self.padding(expected["data_offset"], size):
            raise ValueError("TAR member padding hash corrupt")
        self.payload_bytes += size
        self.position = expected["padded_end"]
