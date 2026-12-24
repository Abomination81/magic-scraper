"""Bounded gzip headers, raw deflate, member checksums and explicit final EOF."""

import hashlib
import struct
import zlib

from .archive_spec import ArchiveProblem
from .dataset_source import bounded_json

CHUNK = 65536


class Reader:
    def __init__(self, stream, tick):
        self.stream, self.tick = stream, tick
        self.buffer, self.offset, self.position = b"", 0, 0
        self.hashed = hashlib.sha256()

    def fill(self):
        if self.offset < len(self.buffer):
            return True
        self.tick()
        self.buffer = self.stream.read(CHUNK)
        self.offset = 0
        self.hashed.update(self.buffer)
        return bool(self.buffer)

    def read(self, size):
        if size < 0 or size > CHUNK:
            raise ValueError("Gzip read size exceeds chunk bound")
        if not self.fill():
            return b""
        count = min(size, len(self.buffer) - self.offset)
        raw = self.buffer[self.offset : self.offset + count]
        self.offset += count
        self.position += count
        return raw

    def exact(self, size):
        parts, left = [], size
        while left:
            raw = self.read(min(CHUNK, left))
            if not raw:
                raise ArchiveProblem("truncated_gzip")
            parts.append(raw)
            left -= len(raw)
        return b"".join(parts)

    def prepend(self, raw):
        self.buffer = raw + self.buffer[self.offset :]
        self.offset = 0
        self.position -= len(raw)

    def cstring(self, maximum):
        parts, size = [], 0
        while self.fill():
            self.tick()
            stop = min(len(self.buffer), self.offset + CHUNK)
            end = self.buffer.find(b"\0", self.offset, stop)
            count = (end + 1 if end >= 0 else stop) - self.offset
            if size + count > maximum:
                raise ArchiveProblem("gzip_header_byte_budget")
            parts.append(self.read(count))
            size += count
            if end >= 0:
                return b"".join(parts)
        raise ArchiveProblem("truncated_gzip_header")

    def padding(self, options, previous):
        count = 0
        while self.fill():
            self.tick()
            raw = self.buffer[self.offset : self.offset + CHUNK]
            zeros = len(raw) - len(raw.lstrip(b"\0"))
            if zeros:
                if not options.allow_zero_padding:
                    raise ArchiveProblem("gzip_zero_padding_rejected")
                if previous + count + zeros > options.max_padding_bytes:
                    raise ArchiveProblem("gzip_padding_byte_budget")
                self.read(zeros)
                count += zeros
            if zeros < len(raw):
                break
        return count


def header(reader, magic, options):
    raw = bytearray(magic + reader.exact(8))
    if raw[:2] != b"\x1f\x8b" or raw[2] != 8 or raw[3] & 0xE0:
        raise ArchiveProblem("invalid_or_unsupported_gzip_header")
    flags = raw[3]

    def add(size):
        if len(raw) + size > options.max_header_bytes:
            raise ArchiveProblem("gzip_header_byte_budget")
        value = reader.exact(size)
        raw.extend(value)
        return value

    if flags & 4:
        add(struct.unpack("<H", add(2))[0])
    for mask in (8, 16):
        if flags & mask:
            raw.extend(reader.cstring(options.max_header_bytes - len(raw)))
    crc16 = None
    if flags & 2:
        expected = zlib.crc32(raw) & 0xFFFF
        crc16 = struct.unpack("<H", add(2))[0]
        if expected != crc16:
            raise ArchiveProblem("gzip_header_crc_mismatch")
    return dict(
        header_hex=raw.hex(),
        header_sha256=hashlib.sha256(raw).hexdigest(),
        header_bytes=len(raw),
        flags=flags,
        header_crc16=crc16,
    )


def decode_gzip(stream, write, options, *, tick=lambda: None):
    """Callback bytes remain provisional until every trailer and final EOF validate."""
    reader = Reader(stream, tick)
    members, written, padding, metadata_bytes = [], 0, 0, 0
    overall = hashlib.sha256()
    while True:
        tick()
        if members:
            padding += reader.padding(options, padding)
        start = reader.position
        magic = reader.read(2)
        if not magic:
            if not members:
                raise ArchiveProblem("empty_gzip_stream")
            break
        if len(magic) == 1:
            magic += reader.exact(1)
        if len(members) >= options.max_members:
            raise ArchiveProblem("gzip_member_count_budget")
        metadata = header(reader, magic, options)
        decoder = zlib.decompressobj(-15)
        crc, logical_start = 0, written
        payload = hashlib.sha256()
        while not decoder.eof:
            tick()
            raw = decoder.unconsumed_tail or reader.read(CHUNK)
            if not raw:
                raise ArchiveProblem("truncated_gzip_deflate")
            try:
                value = decoder.decompress(raw, CHUNK)
            except zlib.error as exc:
                raise ArchiveProblem("invalid_gzip_deflate") from exc
            write(value)  # The caller enforces output/ratio/time limits before storing bytes.
            crc = zlib.crc32(value, crc)
            payload.update(value)
            overall.update(value)
            written += len(value)
        reader.prepend(decoder.unused_data)
        expected, size = struct.unpack("<II", reader.exact(8))
        if crc != expected:
            raise ArchiveProblem("gzip_payload_crc_mismatch")
        if size != ((written - logical_start) & 0xFFFFFFFF):
            raise ArchiveProblem("gzip_isize_mismatch")
        metadata.update(
            ordinal=len(members) + 1,
            compressed_start=start,
            compressed_end=reader.position,
            logical_start=logical_start,
            logical_end=written,
            crc32=crc,
            isize=size,
            sha256=payload.hexdigest(),
        )
        try:
            encoded = bounded_json(metadata, options.max_metadata_bytes)
        except ValueError as exc:
            raise ArchiveProblem("gzip_metadata_byte_budget") from exc
        metadata_bytes += len(encoded.encode())
        if metadata_bytes > options.max_metadata_bytes:
            raise ArchiveProblem("gzip_metadata_byte_budget")
        members.append(metadata)
    return dict(
        members=members,
        expanded_bytes=written,
        sha256=overall.hexdigest(),
        compressed_bytes=reader.position,
        compressed_sha256=reader.hashed.hexdigest(),
        zero_padding_bytes=padding,
        metadata_bytes=metadata_bytes,
    )
