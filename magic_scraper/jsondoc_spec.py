"""Declared JSON document/array selection and extraction contracts."""

from typing import Literal
import fnmatch
from pydantic import Field, field_validator, model_validator
from .jsonl_spec import JSONLinesProblem
from .models import Model
from .dataset_source import valid_pointer
from .delimited_spec import DelimitedRequest


class JSONDocumentRequest(Model):
    source_dir: str = Field(min_length=1, max_length=4000)
    include: list[str] = Field(default_factory=lambda: ["*"], min_length=1, max_length=100)
    exclude: list[str] = Field(default_factory=list, max_length=100)
    bom: Literal["reject", "allow"] = "reject"
    mode: Literal["document", "array_items"] = "document"
    array_pointer: str = ""
    require_records: bool = True
    manifest_fields: list[str] = Field(
        default_factory=lambda: [
            "/file",
            "/path",
            "/filename",
            "/audio_filepath",
            "/audio_path",
            "/video_path",
            "/image_path",
        ],
        max_length=100,
    )
    manifest_base: Literal["auto", "archive_root", "record_directory"] = "auto"
    manifest_bytes_field: str | None = None
    manifest_sha256_field: str | None = None
    require_manifest_matches: bool = False
    batch_items: int = Field(default=256, ge=1, le=10000)
    max_rows_per_run: int = Field(default=1000000, ge=1, le=1000000000)
    max_files: int = Field(default=100000, ge=1, le=2000000)
    max_input_bytes: int = Field(default=100 * 1024**3, ge=1, le=10 * 1024**4)
    max_output_bytes: int = Field(default=100 * 1024**3, ge=1, le=10 * 1024**4)
    max_item_bytes: int = Field(default=2000000, ge=1, le=20000000)
    max_record_bytes: int = Field(default=8000000, ge=128, le=100000000)
    max_metadata_bytes: int = Field(default=4000000, ge=1024, le=20000000)
    max_batch_bytes: int = Field(default=16000000, ge=128, le=200000000)
    max_depth: int = Field(default=64, ge=1, le=256)
    max_scope_keys: int = Field(default=100000, ge=1, le=1000000)
    max_scope_key_bytes: int = Field(default=16 * 1024**2, ge=1, le=200000000)
    max_scan_tokens: int = Field(default=100000000, ge=1, le=1000000000)
    max_tokens: int = Field(default=1000000, ge=1, le=10000000)
    max_token_bytes: int = Field(default=1000000, ge=1, le=20000000)
    max_manifest_members: int = Field(default=1000000, ge=1, le=10000000)
    max_manifest_index_bytes: int = Field(default=1024**3, ge=1024, le=100 * 1024**3)
    max_references_per_item: int = Field(default=1000, ge=1, le=100000)
    max_references_per_batch: int = Field(default=10000, ge=1, le=1000000)
    max_seconds: float = Field(default=1800.0, ge=0.01, le=86400)
    max_validation_seconds: float = Field(default=600.0, ge=0.01, le=86400)

    @field_validator("include", "exclude")
    @classmethod
    def patterns(cls, values):
        return DelimitedRequest.patterns(values)

    @field_validator("manifest_fields")
    @classmethod
    def paths(cls, values):
        return list(dict.fromkeys(valid_pointer(v) for v in values))

    @field_validator("manifest_bytes_field", "manifest_sha256_field")
    @classmethod
    def path(cls, value):
        return valid_pointer(value) if value is not None else value

    @property
    def max_references_per_line(self):
        return self.max_references_per_item

    @field_validator("array_pointer")
    @classmethod
    def pointer(cls, value):
        return valid_pointer(value)

    @model_validator(mode="after")
    def selection(self):
        if self.mode == "document" and self.array_pointer:
            raise ValueError("array_pointer requires mode=array_items")
        return self

    def identity(self):
        return {
            k: v
            for k, v in self.model_dump().items()
            if not k.startswith("max_") and k not in {"source_dir", "batch_items"}
        }


JSONDocumentProblem = JSONLinesProblem


def named_jsondocument(name, content_type=""):
    return name.lower().endswith((".json", ".geojson")) or content_type.lower().split(";", 1)[0] in {
        "application/json",
        "application/geo+json",
    }


def selected_jsondocument(name, content_type, policy):
    return policy is not None and (
        named_jsondocument(name, content_type)
        or policy.include != ["*"]
        and any(fnmatch.fnmatchcase(name, pattern) for pattern in policy.include)
        and not any(fnmatch.fnmatchcase(name, pattern) for pattern in policy.exclude)
    )
