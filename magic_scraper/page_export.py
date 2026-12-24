"""Validated one-step hierarchical JSON and relational CSV export for compact MCP runs."""

from __future__ import annotations

import asyncio
import csv
from contextlib import nullcontext
from datetime import datetime, timezone
from io import BytesIO
import os
from pathlib import Path
import re
import stat
import sys
from tempfile import TemporaryDirectory
from threading import Event
from urllib.parse import urlsplit
from uuid import uuid4

from .batch import no_symlink
from .keychain_results import (
    MAX_LINE,
    _decode_saved_row,
    _positioned_reader,
    _section_path,
    encode,
    load_index,
    run_path,
)
from .urls import clean

PREFIX_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
PRIMARY_EXPORT_SECTIONS = (
    "records",
    "embedded_records",
    "network_records",
    "document",
    "text",
    "links",
)


def _derive_prefix(url: str, fallback: str) -> str:
    if url:
        parts = urlsplit(url)
        host = re.sub(r"[^A-Za-z0-9]+", "_", parts.hostname or "").strip("_")
        leaf = re.sub(r"[^A-Za-z0-9]+", "_", Path(parts.path).stem).strip("_")
        combined = "_".join(piece for piece in (host, leaf) if piece)[:60].strip("_")
        if combined and combined[0].isalnum():
            return combined.lower()
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", fallback).strip("_")[:60]
    return cleaned.lower() if cleaned and cleaned[0].isalnum() else "scrape"


def _check_destination(directory: Path) -> None:
    no_symlink(directory)
    for parent in directory.parents:
        # macOS puts its system temporary directories under /private.
        if (
            sys.platform == "darwin"
            and str(parent) in ("/tmp", "/var")
            and parent.resolve() == Path("/private") / parent.name
        ):
            continue
        no_symlink(parent)


def validate_export_target(output_dir: str = "", out_prefix: str = "") -> tuple[Path | None, str]:
    if not output_dir and not out_prefix:
        return None, ""
    if "\x00" in output_dir or "\x00" in out_prefix or len(output_dir) > 4000:
        raise ValueError("Invalid export path or prefix")
    if out_prefix and not PREFIX_PATTERN.fullmatch(out_prefix):
        raise ValueError("out_prefix must match ^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
    try:
        raw_dir = Path(output_dir).expanduser() if output_dir else (Path.cwd() / "data")
    except RuntimeError as exc:
        raise ValueError("Cannot expand export directory") from exc
    if not raw_dir.is_absolute():
        raw_dir = Path.cwd() / raw_dir
    _check_destination(raw_dir)
    try:
        if not stat.S_ISDIR(raw_dir.stat().st_mode):
            raise ValueError("Export destination (--out) must be a directory")
    except FileNotFoundError:
        pass  # Only create a destination after the run is released.
    except NotADirectoryError as exc:
        raise ValueError("A parent of the export destination (--out) is not a directory") from exc
    return raw_dir, out_prefix


def _flatten_record(value: dict, prefix: str = "", depth: int = 0) -> dict[str, object]:
    """Keep simple dotted paths readable and escape separators inside literal keys."""
    flat = {}
    for key, item in value.items():
        part = key.replace("\\", "\\\\").replace(".", "\\.") or r"\0"
        name = f"{prefix}.{part}" if prefix else part
        if isinstance(item, dict) and item and depth < 4:
            flat.update(_flatten_record(item, name, depth + 1))
        elif isinstance(item, (list, dict)):
            flat[name] = encode(item)
        else:
            flat[name] = item
    return flat


def _csv_row(row, section: str, number: int) -> dict[str, object]:
    if isinstance(row, dict):
        return _flatten_record(row)
    if section == "text" and isinstance(row, str):
        return {"line": number, "text": row}
    if isinstance(row, list):
        return {"index": number, "values": encode(row)}
    return {"index": number, "value": row}


def _rows(stream, count: int, cancelled: Event | None):
    stream.seek(0)
    for number in range(1, count + 1):
        if cancelled is not None and cancelled.is_set():
            raise asyncio.CancelledError
        raw = stream.readline(MAX_LINE + 1)
        if not raw or len(raw) > MAX_LINE:
            raise ValueError("Missing or oversized row in saved result")
        yield number, _decode_saved_row(raw, number - 1)
    if stream.read(1):
        raise ValueError("Unexpected trailing data in saved result")


def _write_pair(stream, metadata: dict, document, table, cancelled: Event | None) -> str:
    # Hold only the column union and the current row. Rewind the same verified
    # file to emit the CSV once its entire header (including late keys) is known.
    columns = {}
    section = metadata["section"]
    count = metadata["row_count"]
    document.write(encode(metadata)[:-1] + ',"records":[')
    for number, row in _rows(stream, count, cancelled):
        document.write("\n" if number == 1 else ",\n")
        document.write(encode(row))
        for column in _csv_row(row, section, number):
            columns.setdefault(column, None)
    document.write("]}\n")

    timestamp = "fetched_at"
    while timestamp in columns:
        timestamp = "_" + timestamp
    writer = csv.writer(table)
    writer.writerow([*columns, timestamp])
    for number, row in _rows(stream, count, cancelled):
        values = _csv_row(row, section, number)
        writer.writerow([*(values.get(key) for key in columns), metadata["fetched_at"]])
    return timestamp


def _choose_section(index: dict, section: str) -> str:
    sections = index["sections"]
    if "strict" in index:
        review = index["strict"]
        records = sections.get("records")
        if (
            review.get("accepted") is not True
            or type(review.get("released_rows")) is not int
            or review["released_rows"] <= 0
            or not isinstance(records, dict)
            or records.get("rows") != review["released_rows"]
        ):
            raise ValueError("Strict review required. Inspect saved sections without exporting.")
    if section:
        if section not in sections:
            raise ValueError(f"Unknown section '{section}' for export")
        return section
    if index.get("product_hold") and "records" not in sections:
        raise ValueError("Product review required. Choose an explicit section for inspection.")
    return next((name for name in PRIMARY_EXPORT_SECTIONS if name in sections), next(iter(sections), ""))


def _private_file(path: Path):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    return os.fdopen(fd, "w", encoding="utf-8", newline="")


def _sync_directory(directory: Path) -> None:
    if os.name != "posix":
        return
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish_pair(staging: Path, destination: Path, cancelled: Event | None) -> None:
    # Flush the entries before committing. A single same-directory rename
    # publishes both files, even if the process exits before returning a receipt.
    _sync_directory(staging)
    _check_destination(destination)
    if destination.exists():
        raise FileExistsError("An export with the same name already exists")
    if cancelled is not None and cancelled.is_set():
        raise asyncio.CancelledError
    os.rename(staging, destination)
    try:
        _sync_directory(destination.parent)
    except OSError as exc:
        # The pair is already visible. Never delete it on a late sync error.
        raise OSError(f"Export published at {destination}, but syncing its parent directory failed") from exc


async def export_saved(run_id: str, *, section: str = "", output_dir: str = "", out_prefix: str = ""):
    """Stop a worker that is still preparing an export when its caller cancels."""
    cancelled = Event()
    try:
        return await asyncio.to_thread(
            export_run,
            run_id,
            section=section,
            output_dir=output_dir,
            out_prefix=out_prefix,
            cancelled=cancelled,
        )
    except asyncio.CancelledError:
        cancelled.set()
        raise


def export_run(
    run_id: str,
    *,
    section: str = "",
    output_dir: str = "",
    out_prefix: str = "",
    cancelled: Event | None = None,
) -> dict[str, object] | None:
    target_dir, validated_prefix = validate_export_target(output_dir, out_prefix)
    if target_dir is None:
        return None

    root = run_path(run_id)
    index = load_index(root)
    chosen = _choose_section(index, section)
    receipt = index["sections"][chosen] if chosen else None
    if chosen:
        path = _section_path(root, receipt)
        reader = _positioned_reader(path, receipt, 0, verify_full=True)
    else:
        reader = nullcontext((BytesIO(), 0))
    selected = chosen or "records"
    now = datetime.now(timezone.utc)
    metadata = {
        "run_id": run_id,
        "fetched_at": now.isoformat(),
        "source_url": clean(index.get("url", "")),
        "status": index.get("status", ""),
        "stop": index.get("stop", ""),
        "section": selected,
        "row_count": receipt["rows"] if receipt is not None else 0,
    }
    prefix = validated_prefix or _derive_prefix(index.get("url", ""), selected)
    stem = f"{prefix}_{now:%Y%m%d_%H%M%S}_{uuid4().hex[:16]}"

    target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    _check_destination(target_dir)
    base_dir = target_dir.resolve()
    destination = base_dir / stem
    json_path = destination / f"{stem}.json"
    csv_path = destination / f"{stem}.csv"

    with TemporaryDirectory(prefix=".writing-", dir=base_dir) as scratch:
        staging = Path(scratch)
        document = staging / json_path.name
        table = staging / csv_path.name
        with reader as (stream, _), _private_file(document) as output, _private_file(table) as csv_file:
            timestamp = _write_pair(stream, metadata, output, csv_file, cancelled)
            for handle in (output, csv_file):
                handle.flush()
                os.fsync(handle.fileno())
        _publish_pair(staging, destination, cancelled)

    return {
        "fetched_at": metadata["fetched_at"],
        "fetched_at_column": timestamp,
        "section": selected,
        "rows": metadata["row_count"],
        "export_dir": str(destination),
        "json_path": str(json_path),
        "csv_path": str(csv_path),
    }
