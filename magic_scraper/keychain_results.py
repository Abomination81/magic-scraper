"""Small MCP replies backed by private, seekable local results."""

from bisect import bisect_right
from collections import OrderedDict
from contextlib import contextmanager
import hashlib
import json
import math
import os
import re
from pathlib import Path
from threading import Lock
from uuid import uuid4

from .artifacts import atomic_write
from .batch import no_symlink
from .file_batch import export_jsonl
from .models import utcnow
from .recipes import MISSING, pointer
from .state_paths import data_dir
from .urls import clean

ROOT = data_dir() / "keychain"
REPLY_CHARS = 12_000
MAX_LINE = 20_000_000
INDEX_BLOCK_BYTES = 128 * 1024
INDEX_LIMIT = 32
_RUN_ID = re.compile("[0-9a-f]{32}")
_indexes = OrderedDict()
_index_lock = Lock()


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def run_path(run_id: str) -> Path:
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise ValueError("Invalid run_id")
    path = ROOT / run_id
    no_symlink(ROOT)
    no_symlink(path)
    return path


def start_run():
    path = run_path(uuid4().hex)
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.mkdir(mode=0o700)
    return path


def save_index(path: Path, summary: dict, sections: dict):
    index = dict(run_id=path.name, saved_at=utcnow(), **summary, sections=sections)
    atomic_write(path / "index.json", encode(index))
    return index


def write_sections(path, sections):
    return {
        name: export_jsonl(path / f"{name}.jsonl", (clean(row) for row in rows))
        for name, rows in sections.items()
        if rows
    }


def save_failure_trace(failure: dict) -> str:
    """Keep only the bounded acquisition evidence. No page, request URLs or exportable rows."""
    path = start_run()
    sections = write_sections(path, {"acquisition_failure": [failure]})
    save_index(path, {"status": "failed", "stop": failure["reason"], "pages": 0}, sections)
    return path.name


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return obj


def _finite_float(text):
    number = float(text)
    if not math.isfinite(number):
        raise ValueError("Nonfinite JSON number")
    return number


_DECODER = json.JSONDecoder(
    object_pairs_hook=_unique_object, parse_float=_finite_float, parse_constant=_finite_float
)


def _decode_json(raw: bytes):
    value = _DECODER.decode(raw.decode("utf-8"))
    # The JSON decoder accepts unpaired surrogate escapes even in strict UTF-8 input.
    if b"\\u" in raw:
        encode(value).encode("utf-8")
    return value


def _validate_index(index, expected_run_id=None):
    if not isinstance(index, dict) or not isinstance(index.get("sections"), dict):
        raise ValueError("Invalid saved run index (expected a sections object)")
    if "url" in index and not isinstance(index["url"], str):
        raise ValueError("Invalid URL in saved run index")
    if "strict" in index and not isinstance(index["strict"], dict):
        raise ValueError("Invalid strict review in saved run index")
    # Older indexes may omit the ID. An explicit ID must identify this run.
    if "run_id" in index:
        run_id = index["run_id"]
        if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
            raise ValueError("Invalid run ID in saved run index")
        if expected_run_id is not None and run_id != expected_run_id:
            raise ValueError("The saved run index has a different run ID")
    for name, receipt in index["sections"].items():
        if not isinstance(name, str) or not name:
            raise ValueError("Invalid section name in saved run index")
        if not isinstance(receipt, dict):
            raise ValueError("Expected a section receipt object in saved run index")
        for field in ("rows", "bytes"):
            if type(receipt.get(field)) is not int or receipt[field] < 0:
                raise ValueError(f"Invalid saved run receipt ({field} must be a nonnegative integer)")
        path = receipt.get("path")
        if not isinstance(path, str) or not path or "\x00" in path:
            raise ValueError("Invalid saved run receipt path")
        digest = receipt.get("sha256")
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("Invalid saved run receipt sha256")


def load_index(path):
    file = path / "index.json"
    no_symlink(file)
    if not file.is_file():
        raise ValueError("Unknown run_id or run has no saved result yet")
    try:
        index = _decode_json(file.read_bytes())
    except (ValueError, RecursionError):
        raise ValueError("Invalid JSON in saved run index") from None
    _validate_index(index, path.name)
    return index


def brief(index, offset=0, limit=50):
    _validate_index(index)
    result = {k: v for k, v in index.items() if k != "sections"}
    primary = (
        "records",
        "text",
        "links",
        "pages",
        "pagination",
        "sources",
        "network",
        "tables",
        "diagnostics",
        "downloads",
    )
    entries = sorted(index["sections"].items(), key=lambda entry: entry[0] not in primary)
    result["sections"] = {k: v["rows"] for k, v in entries[offset : offset + limit]}
    if offset + limit < len(entries):
        result["next_offset"] = offset + limit
    return result


def _section_path(root, receipt):
    path = Path(receipt["path"])
    no_symlink(path)
    if (
        not path.resolve().is_relative_to(root.resolve())
        or not path.is_file()
        or path.stat().st_size != receipt["bytes"]
    ):
        raise ValueError("Result file moved or changed")
    return path


def checked_file(root, receipt):
    path = _section_path(root, receipt)
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != receipt["sha256"]:
            raise ValueError("Result file changed")
    return path


def _version(stat):
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _verified_index(stream, receipt):
    """Build sparse (row, byte) positions in the same pass that verifies the receipt."""
    positions = [(0, 0)]
    digest = hashlib.sha256()
    rows = 0
    last = b""
    # Bound the index even for multigigabyte collection artifacts.
    stride = max(1, receipt["bytes"] // (4096 * INDEX_BLOCK_BYTES) + 1)
    blocks = 0
    while block := stream.read(INDEX_BLOCK_BYTES):
        digest.update(block)
        rows += block.count(b"\n")
        blocks += 1
        last = block[-1:]
        if blocks % stride == 0 and (end := block.rfind(b"\n")) >= 0:
            positions.append((rows, stream.tell() - len(block) + end + 1))
    if last and last != b"\n":
        rows += 1
    if digest.hexdigest() != receipt["sha256"] or rows != receipt["rows"]:
        raise ValueError("Result file changed or row count differs from receipt")
    return positions


@contextmanager
def _positioned_reader(path, receipt, offset, verify_full):
    """Reuse verified offsets only for the same unchanged local file and receipt."""
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as stream:
        before = _version(os.fstat(stream.fileno()))
        if before[2] != receipt["bytes"]:
            raise ValueError("Result file changed")
        key = (path, before, receipt["sha256"], receipt["rows"])
        # Windows ctime is the creation time, so it cannot identify edits.
        cacheable = os.name == "posix" and before[1] != 0 and receipt["bytes"] >= INDEX_BLOCK_BYTES
        positions = None
        if cacheable and not verify_full:
            with _index_lock:
                positions = _indexes.get(key)
                if positions is not None:
                    _indexes.move_to_end(key)
        if positions is None:
            positions = _verified_index(stream, receipt)
            if cacheable and _version(os.fstat(stream.fileno())) == before:
                with _index_lock:
                    _indexes[key] = positions
                    if len(_indexes) > INDEX_LIMIT:
                        _indexes.popitem(last=False)
        row, start = positions[bisect_right(positions, (offset, receipt["bytes"])) - 1]
        stream.seek(start)
        yield stream, row
        # Compare fstat against fstat only: on Windows os.stat(path) reports the
        # creation time while fstat reports the last write, so a cross-call stat
        # comparison false-positives after the tmp + os.replace write (#1).
        if _version(os.fstat(stream.fileno())) != before:
            raise ValueError("Result file changed during read")


def _decode_saved_row(raw: bytes, offset: int):
    """Validate the source row before redaction, projection or search can mask invalid data."""
    try:
        return clean(_decode_json(raw))
    except (ValueError, RecursionError):
        raise ValueError(f"Invalid saved JSON row at offset {offset}") from None


def read_saved(
    run_id, section="", offset=0, limit=25, fields=None, contains="", char_offset=0, verify_full=False
):
    """Offsets count source rows. A character cursor belongs to exactly one matching row."""
    if any(type(n) is not int for n in (offset, char_offset, limit)):
        raise ValueError("offset, char_offset and limit must be integers")
    if offset < 0 or char_offset < 0 or not 1 <= limit <= 100:
        raise ValueError("Use nonnegative offsets and limit 1–100")
    if not isinstance(contains, str) or len(contains) > 512:
        raise ValueError("Use at most 512 search characters")
    if fields is not None and (
        not isinstance(fields, (list, tuple))
        or len(fields) > 64
        or any(not isinstance(k, str) or len(k) > 256 for k in fields)
    ):
        raise ValueError("Request at most 64 fields of up to 256 characters")
    root = run_path(run_id)
    index = load_index(root)
    if not section:
        # Batch progress and section pagination both use next_offset.
        index.pop("next_offset", None)
        return brief(index, offset, limit)
    if section not in index["sections"]:
        return {"status": "unknown_section", "available": list(index["sections"])[:50]}
    receipt = index["sections"][section]
    path = _section_path(root, receipt)
    remaining = REPLY_CHARS
    query = contains.casefold()
    with _positioned_reader(path, receipt, offset, verify_full) as (stream, first):
        total = receipt["rows"]
        if char_offset and offset >= total:
            raise ValueError("char_offset requires an existing row")
        result = dict(
            run_id=run_id, section=section, total=total, rows=[], path=str(path), sha256=receipt["sha256"]
        )
        for number in range(first, total):
            if len(result["rows"]) >= limit or number - offset >= 10_000:
                result["next_offset"] = number
                break
            raw = stream.readline(MAX_LINE + 1)
            if not raw or len(raw) > MAX_LINE:
                raise ValueError(f"Missing or oversized row in saved result at offset {number}")
            if number < offset:
                continue
            row = _decode_saved_row(raw, number)
            if fields and isinstance(row, dict):
                projected = {}
                for field in fields:
                    if field in row:
                        projected[field] = row[field]
                    elif field.startswith("/") and (value := pointer(row, field)) is not MISSING:
                        projected[field] = value
                row = projected
            text = encode(row)
            if query and query not in text.casefold():
                if char_offset:
                    raise ValueError("char_offset requires the requested row to match the filter")
                continue
            if len(text) > remaining or char_offset:
                if result["rows"]:
                    result["next_offset"] = number
                    break
                if char_offset >= len(text):
                    raise ValueError("char_offset exceeds this row")
                chunk = text[char_offset : char_offset + REPLY_CHARS // 2]
                result.update(row_offset=number, json_fragment=chunk)
                if char_offset + len(chunk) < len(text):
                    result.update(next_offset=number, next_char_offset=char_offset + len(chunk))
                elif number + 1 < total:
                    result["next_offset"] = number + 1
                break
            result["rows"].append(row)
            remaining -= len(text) + 1
    return result


def tool_reply(name, data):
    """Retain a full specialist reply when it would overwhelm the agent."""
    if len(encode(data)) <= REPLY_CHARS:
        return data
    path = start_run()
    parts = {
        k: v
        for k, v in data.items()
        if k != "_summary" and isinstance(v, list) and v and re.fullmatch(r"\w{1,64}", k)
    }
    rest = {k: v for k, v in data.items() if k not in parts}
    sections = write_sections(path, {"_summary": [rest], **parts})
    return brief(
        save_index(
            path,
            {
                "tool": name,
                "status": data.get("status", "saved"),
                "hint": "Use read_result on _summary and the listed arrays.",
            },
            sections,
        )
    )
