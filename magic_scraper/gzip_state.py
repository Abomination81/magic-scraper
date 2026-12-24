"""Structural checks for gzip provenance, with full stream replay in ArchiveJob."""

import io
import re

from .archive_spec import ArchiveProblem
from .archive_zip import member_name
from .dataset_source import decode
from .gzip_reader import Reader, header
from .gzip_spec import GzipOptions
from .recipes import canonical


def integer(value, minimum=0, maximum=None):
    return type(value) is int and value >= minimum and (maximum is None or value <= maximum)


def sha(value):
    return isinstance(value, str) and bool(re.fullmatch("[a-f0-9]{64}", value))


def validate_gzip(db, value, limits, tick):
    try:
        _validate(db, value, limits, tick)
    except (KeyError, TypeError, IndexError, ArchiveProblem) as exc:
        raise ValueError("Gzip member provenance corrupt") from exc


def _validate(db, value, limits, tick):
    entry = value["entry"]
    source = decode(db.execute("SELECT body FROM sources WHERE id=?", (value["source"],)).fetchone()[0])
    receipt = entry["gzip"]
    options = getattr(limits, "gzip", None)
    if (
        entry["ordinal"] != 1
        or entry["directory"] is not False
        or type(entry["selected"]) is not bool
        or entry["size_basis"] != "verified_decompression"
        or entry["unsupported_reason"] != ""
        or member_name(entry["name"]) != entry["name"]
        or entry["name"].endswith("/")
        or entry["original_name"] != entry["name"]
        or entry["name_source"] not in {"declared", "observed_source_name"}
        or not isinstance(entry["observed_names"], list)
        or any(not isinstance(n, str) for n in entry["observed_names"])
        or entry["observed_names"] != sorted(set(entry["observed_names"]))
        or not integer(receipt["expanded_bytes"])
        or receipt["expanded_bytes"] != entry["declared_bytes"]
        or receipt["compressed_bytes"] != source["bytes"]
        or entry["compressed_bytes"] != source["bytes"]
        or receipt["compressed_sha256"] != source["sha256"]
        or not sha(receipt["sha256"])
        or not integer(receipt["zero_padding_bytes"])
        or not integer(receipt["metadata_bytes"])
        or not isinstance(receipt["members"], list)
        or not receipt["members"]
        or value["status"] == "complete"
        and (value["sha256"] != receipt["sha256"] or value["bytes"] != receipt["expanded_bytes"])
    ):
        raise ValueError("Gzip logical member receipt corrupt")
    if options and (
        len(receipt["members"]) > options.max_members
        or receipt["metadata_bytes"] > options.max_metadata_bytes
        or receipt["zero_padding_bytes"] > options.max_padding_bytes
        or not options.allow_zero_padding
        and receipt["zero_padding_bytes"]
        or options.logical_name
        and entry["name"] != options.logical_name
    ):
        raise ValueError("Gzip receipt exceeds configured bounds")
    parse_options = options or GzipOptions(max_header_bytes=1000000)
    compressed = logical = padding = metadata = 0
    for ordinal, item in enumerate(receipt["members"], 1):
        tick()
        if (
            not isinstance(item["header_hex"], str)
            or len(item["header_hex"]) > parse_options.max_header_bytes * 2
        ):
            raise ValueError("Gzip header receipt exceeds bound")
        raw = bytes.fromhex(item["header_hex"])
        reader = Reader(io.BytesIO(raw[2:]), tick)
        verified = header(reader, raw[:2], parse_options)
        if reader.position != len(raw) - 2 or any(item[k] != v for k, v in verified.items()):
            raise ValueError("Gzip header receipt corrupt")
        if (
            item["ordinal"] != ordinal
            or not sha(item["sha256"])
            or not integer(item["compressed_start"], compressed)
            or ordinal == 1
            and item["compressed_start"] != 0
            or not integer(item["compressed_end"], item["compressed_start"] + len(raw) + 10, source["bytes"])
            or item["logical_start"] != logical
            or not integer(item["logical_end"], logical)
            or not integer(item["crc32"], maximum=0xFFFFFFFF)
            or not integer(item["isize"], maximum=0xFFFFFFFF)
            or item["isize"] != ((item["logical_end"] - logical) & 0xFFFFFFFF)
        ):
            raise ValueError("Gzip member positions or checksum receipt corrupt")
        padding += item["compressed_start"] - compressed
        compressed, logical = item["compressed_end"], item["logical_end"]
        metadata += len(canonical(item).encode())
    padding += source["bytes"] - compressed
    if (
        logical != receipt["expanded_bytes"]
        or padding != receipt["zero_padding_bytes"]
        or metadata != receipt["metadata_bytes"]
    ):
        raise ValueError("Gzip stream totals corrupt")
