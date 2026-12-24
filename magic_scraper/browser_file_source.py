"""Validated local captured-file sources for the existing PDF/Parquet extractors."""

import fnmatch
import hashlib
import time
from pathlib import Path

from .batch import no_symlink
from .batch_spec import digest, read_json
from .browser_file_spec import payload_path, validate_capture, verify_payload
from .dataset_source import file_mark
from .recipes import canonical
from .browser_inspection import verify_inspection


class BrowserFileSource:
    def __init__(self, path, limits):
        self.path = Path(path).expanduser().absolute()
        self.limits = limits
        self.started = time.monotonic()
        self.records = []
        self.groups = {}
        no_symlink(self.path)
        no_symlink(self.path / "files.lock")

    def tick(self):
        if time.monotonic() - self.started > self.limits.max_validation_seconds:
            raise ValueError("Browser file source validation time bound exceeded")

    def open(self):
        path = self.path / "browser-files.json"
        no_symlink(path)
        self.mark = file_mark(path)
        value = read_json(path, min(128 * 1024**2, self.limits.max_metadata_bytes * self.limits.max_files))[0]
        if (
            not isinstance(value, dict)
            or set(value) != {"schema_version", "kind", "records", "sha256"}
            or value["schema_version"] != 1
            or value["kind"] != "browser_files"
        ):
            raise ValueError("Browser file source manifest corrupt")
        records = value["records"]
        if (
            not isinstance(records, list)
            or len(records) > self.limits.max_files
            or digest(canonical(records)) != value["sha256"]
        ):
            raise ValueError("Browser file source inventory seal or bound changed")
        seen = set()
        for raw in records:
            self.tick()
            if len(canonical(raw).encode()) > self.limits.max_metadata_bytes:
                raise ValueError("Browser file source metadata bound exceeded")
            item = validate_capture(raw)
            if item.id in seen:
                raise ValueError("Duplicate browser file observation")
            seen.add(item.id)
            self.records.append(raw)
            self.groups.setdefault(item.sha256, []).append(raw)
        if file_mark(path) != self.mark:
            raise ValueError("Browser file manifest changed during validation")
        hashed, size = hashlib.sha256(), 0
        for row in self.associations():
            raw = (canonical(row) + "\n").encode()
            size += len(raw)
            hashed.update(raw)
        self.report = {
            "accepted": True,
            "source_kind": "browser_files",
            "artifacts": {
                "associations": {"rows": len(records), "bytes": size, "sha256": hashed.hexdigest()}
            },
        }

    def prepare(self):
        if file_mark(self.path / "browser-files.json") != self.mark:
            raise ValueError("Browser file manifest changed")

    def associations(self):
        for index, row in enumerate(self.records, 1):
            yield {
                "ordinal": index,
                "task": row["sha256"],
                "item": {"name": row["name"], "source_kind": "browser_capture", "provenance": row},
                "status": "complete",
                "file": str(payload_path(self.path, row["sha256"])),
                "result": {
                    "sha256": row["sha256"],
                    "bytes": row["bytes"],
                    "integrity": "local_sha256_browser_capture",
                },
            }

    def files(self, *, observed_type=False):
        total = 0
        for key, records in sorted(self.groups.items()):
            self.tick()
            row = records[0]
            if any(r["bytes"] != row["bytes"] for r in records):
                raise ValueError("Browser payload metadata disagreement")
            total += row["bytes"]
            if total > self.limits.max_input_bytes:
                raise ValueError("Browser payloads exceed max_input_bytes")
            path = payload_path(self.path, key)
            mark = verify_payload(path, row, self.tick)
            for capture in records:
                check = verify_inspection(path, capture, self.tick)
                if not check["eligible"]:
                    raise ValueError(
                        "Browser source contains quarantined capture: " + check["classification"]
                    )
            with path.open("rb") as stream:
                magic = stream.read(4).hex()
            yield {
                "id": key,
                "file": str(path),
                "name": row["name"],
                "sha256": key,
                "bytes": row["bytes"],
                "item": {
                    "source_kind": "browser_capture",
                    "name": row["name"],
                    "capture_ids": [r["id"] for r in records],
                },
                "magic": magic,
                "mark": mark,
            }
        self.prepare()

    def selected_names(self, key, include, exclude, *, url_names=False):
        yield from (
            r["name"]
            for r in self.groups[key]
            if any(fnmatch.fnmatchcase(r["name"], p) for p in include)
            and not any(fnmatch.fnmatchcase(r["name"], p) for p in exclude)
        )

    def selection(self, key, include, exclude, suffix=".parquet", *, url_names=False):
        names = list(self.selected_names(key, include, exclude, url_names=url_names))
        return bool(names), any(n.lower().endswith(suffix) for n in names)

    def close(self):
        pass
