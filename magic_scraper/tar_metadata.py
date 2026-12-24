"""Bounded TAR headers and explicit PAX/GNU name and size interpretation."""

import hashlib
import re
import tarfile

from .archive_spec import ArchiveProblem
from .archive_zip import member_name
from .dataset_source import bounded_json

EXTENSIONS = {
    tarfile.XHDTYPE,
    tarfile.XGLTYPE,
    tarfile.SOLARIS_XHDTYPE,
    tarfile.GNUTYPE_LONGNAME,
    tarfile.GNUTYPE_LONGLINK,
}
REGULAR = {tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.CONTTYPE}
SPECIAL = {
    tarfile.LNKTYPE: "hardlink_member",
    tarfile.SYMTYPE: "symlink_member",
    tarfile.CHRTYPE: "character_device_member",
    tarfile.BLKTYPE: "block_device_member",
    tarfile.FIFOTYPE: "fifo_member",
}


def decode_text(raw, encoding):
    try:
        value = raw.decode(encoding)
    except UnicodeError as exc:
        raise ArchiveProblem("unsupported_tar_text_encoding") from exc
    if "\0" in value:
        raise ArchiveProblem("ambiguous_tar_text")
    return value


def parse_header(raw, options):
    try:
        info = tarfile.TarInfo.frombuf(raw, options.name_encoding, "strict")
    except (tarfile.HeaderError, ValueError, UnicodeError, OverflowError) as exc:
        raise ArchiveProblem("invalid_tar_header") from exc
    if info.size < 0:
        raise ArchiveProblem("negative_tar_member_size")
    if info.type == tarfile.GNUTYPE_SPARSE:
        raise ArchiveProblem("unsupported_tar_sparse_format")
    original = decode_text(raw[:100].split(b"\0", 1)[0], options.name_encoding)
    prefix = (
        decode_text(raw[345:500].split(b"\0", 1)[0], options.name_encoding)
        if raw[257:263] == b"ustar\0"
        else ""
    )
    if prefix:
        original = prefix + "/" + original
    info.name = original.rstrip("/") if info.isdir() else original
    return info, original


def pax_fields(raw, options):
    values, position, count = {}, 0, 0
    while position < len(raw):
        stop = raw.find(b" ", position, min(position + 22, len(raw)))
        number = raw[position:stop] if stop >= 0 else b""
        if not re.fullmatch(rb"[1-9][0-9]{0,19}", number):
            raise ArchiveProblem("invalid_tar_pax_length")
        size = int(number)
        end = position + size
        if size < 5 or end > len(raw) or stop + 1 >= end or raw[end - 1 : end] != b"\n":
            raise ArchiveProblem("invalid_tar_pax_record")
        key, equal, value = raw[stop + 1 : end - 1].partition(b"=")
        if not key or not equal:
            raise ArchiveProblem("invalid_tar_pax_record")
        name = decode_text(key, "utf-8")
        if any(c in name for c in "=\n\r"):
            raise ArchiveProblem("invalid_tar_pax_keyword")
        count += 1
        if count > options.max_pax_fields:
            raise ArchiveProblem("tar_pax_field_budget")
        values[name] = value.hex()  # Duplicate keys use the final record; raw bytes remain in evidence.
        position = end
    return values


class Extensions:
    def __init__(self, request):
        self.request, self.options = request, request.tar
        self.global_pax, self.local_pax = {}, {}
        self.long_name = self.long_link = None
        self.pending = []
        self.chain = hashlib.sha256(b"").hexdigest()

    def add(self, offset, raw_header, info, body):
        row = dict(
            offset=offset,
            type=info.type.hex(),
            header_hex=raw_header.hex(),
            header_sha256=hashlib.sha256(raw_header).hexdigest(),
            body_hex=body.hex(),
            body_sha256=hashlib.sha256(body).hexdigest(),
        )
        if info.type in {tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK}:
            value, nul, tail = body.partition(b"\0")
            if not nul or tail.strip(b"\0"):
                raise ArchiveProblem("invalid_tar_gnu_long_text")
            text = decode_text(value, self.options.name_encoding)
            attribute = "long_name" if info.type == tarfile.GNUTYPE_LONGNAME else "long_link"
            previous = getattr(self, attribute)
            if previous is not None and previous != text:
                raise ArchiveProblem("conflicting_tar_long_text")
            setattr(self, attribute, text)
        else:
            values = pax_fields(body, self.options)
            if info.type == tarfile.XGLTYPE:
                self.global_pax.update(values)
                try:
                    encoded = bounded_json(row, self.request.max_metadata_bytes)
                except ValueError as exc:
                    raise ArchiveProblem("tar_extension_metadata_budget") from exc
                self.chain = hashlib.sha256((self.chain + encoded).encode()).hexdigest()
            else:
                self.local_pax.update(values)
        self.pending.append(row)
        if len(self.pending) > self.options.max_pending_extensions:
            raise ArchiveProblem("tar_pending_extension_budget")
        if len(self.global_pax) + len(self.local_pax) > self.options.max_pax_fields:
            raise ArchiveProblem("tar_pax_field_budget")
        try:
            bounded_json([self.global_pax, self.local_pax, self.pending], self.request.max_metadata_bytes)
        except ValueError as exc:
            raise ArchiveProblem("tar_extension_metadata_budget") from exc

    def effective(self, info, original):
        values = dict(self.global_pax)
        values.update(self.local_pax)
        # Empty records delete the corresponding attribute, including its fixed header field.
        # Preserve that tombstone; falling back to a header name/size would invent framing.
        for key in ("path", "size"):
            if key in values and not values[key]:
                raise ArchiveProblem("unsupported_tar_deleted_" + key)
        if any(k.startswith(("GNU.sparse.", "SCHILY.realsize", "SCHILY.sparse.")) for k in values):
            raise ArchiveProblem("unsupported_tar_sparse_format")
        if values.get("SCHILY.filetype") == b"sparse".hex():
            raise ArchiveProblem("unsupported_tar_sparse_format")
        charset = bytes.fromhex(values.get("hdrcharset", ""))
        if charset not in {b"", b"BINARY", b"ISO-IR 10646 2000 UTF-8", b"UTF-8"}:
            raise ArchiveProblem("unsupported_tar_pax_charset")
        encoding = self.options.name_encoding if charset == b"BINARY" else "utf-8"

        def text(key, default):
            return decode_text(bytes.fromhex(values[key]), encoding) if key in values else default

        name, link = text("path", original), text("linkpath", info.linkname)
        for key, long, value in (("path", self.long_name, name), ("linkpath", self.long_link, link)):
            if long is not None and key in self.local_pax and self.local_pax[key] and long != value:
                raise ArchiveProblem("conflicting_tar_name_extensions")
        if self.long_name is not None:
            name = self.long_name
        if self.long_link is not None:
            link = self.long_link
        size = info.size
        if "size" in values:
            raw = bytes.fromhex(values["size"])
            if not re.fullmatch(rb"[0-9]{1,20}", raw):
                raise ArchiveProblem("invalid_tar_pax_size")
            size = int(raw)
        directory = info.isdir()
        normalized = "." if directory and name.rstrip("/") in {".", "./."} else member_name(name)
        metadata = dict(
            pax=values,
            deleted_pax_keywords=sorted(k for k, v in values.items() if not v),
            extensions=self.pending,
            global_chain_sha256=self.chain,
            effective_linkname=link,
        )
        self.local_pax, self.pending = {}, []
        self.long_name = self.long_link = None
        return normalized, name, size, directory, metadata
