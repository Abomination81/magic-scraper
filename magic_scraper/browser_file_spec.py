"""Sealed browser file observations; generated URLs are evidence, never HTTP recipes."""

import hashlib
from pathlib import Path
from typing import Literal

from pydantic import Field, model_serializer, model_validator

from .batch import no_symlink
from .batch_spec import digest
from .dataset_source import file_mark
from .downloads import CHUNK
from .models import Model
from .recipes import canonical


class BrowserFile(Model):
    schema_version: Literal[1, 2, 3] = 1
    id: str = Field(pattern=r"^[a-f0-9]{64}$")
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    bytes: int = Field(ge=0)
    name: str = Field(max_length=1000)
    source_url: str = Field(max_length=8000)
    source_url_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    download_url: str = Field(max_length=8000)
    scheme: Literal["http", "https", "blob", "data"]
    action_id: str = Field(max_length=100)
    phase: str = Field(max_length=100)
    target_id: str = Field(max_length=100)
    targets: list[dict] = Field(max_length=100)
    profile_identity: str | None = Field(default=None, max_length=1000)
    generation: str = Field(pattern=r"^[a-f0-9]{64}$")
    inspection: dict | None = None

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        if self.inspection is None:
            value.pop("inspection", None)
        return value

    @model_validator(mode="after")
    def inspection_contract(self):
        if (self.schema_version >= 2) != (self.inspection is not None):
            raise ValueError("Browser capture inspection version mismatch")
        if self.inspection is not None:
            from .browser_inspection import validate_shape

            validate_shape(self.inspection)
            if self.inspection["version"] != self.schema_version - 1:
                raise ValueError("Browser capture inspection version mismatch")
            if (self.inspection["payload_sha256"], self.inspection["payload_bytes"]) != (
                self.sha256,
                self.bytes,
            ):
                raise ValueError("Browser inspection payload binding changed")
        return self

    def identity(self):
        # Blob UUIDs, event order and replay phase do not identify the source action or payload.
        values = {
            k: getattr(self, k)
            for k in (
                "sha256",
                "bytes",
                "name",
                "source_url_hash",
                "action_id",
                "target_id",
                "profile_identity",
                "generation",
                "scheme",
                "download_url",
            )
        }
        if self.inspection is not None:
            values["inspection"] = self.inspection
        return digest(canonical(values))


def payload_path(directory, key):
    if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
        raise ValueError("Browser payload identity corrupt")
    directory = Path(directory)
    path = directory / "browser-blobs" / key
    for p in (directory, path.parent, path):
        no_symlink(p)
    return path


def verify_payload(path, expected, tick=lambda: None):
    no_symlink(path)
    mark = file_mark(path)
    if mark[2] != expected["bytes"]:
        raise ValueError("Browser payload size changed")
    hashed = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK):
            tick()
            hashed.update(chunk)
    if file_mark(path) != mark or hashed.hexdigest() != expected["sha256"]:
        raise ValueError("Browser payload hash changed")
    return mark


def validate_capture(raw, actions=None):
    from .ui_targets import validate_targets

    item = BrowserFile.model_validate(raw)
    if item.id != item.identity():
        raise ValueError("Browser file capture identity corrupt")
    refs = actions if actions is not None else {t.get("created_action", ""): {} for t in item.targets}
    validate_targets({"targets": item.targets, "frames": []}, refs)
    if item.target_id not in {t["id"] for t in item.targets}:
        raise ValueError("Browser file target missing")
    if (
        actions is not None
        and item.action_id
        and not item.action_id.startswith("bootstrap:")
        and item.action_id not in actions
    ):
        raise ValueError("Browser file source action missing")
    return item


def manifest(records):
    ordered = sorted(records, key=lambda x: x["id"])
    return {
        "schema_version": 1,
        "kind": "browser_files",
        "records": ordered,
        "sha256": digest(canonical(ordered)),
    }
