"""Typed contracts for read-export submission and asynchronous result discovery."""

import re
from typing import Literal

from pydantic import Field, field_validator, model_validator

from .dataset_source import valid_pointer
from .discovery import WRITE
from .file_batch import FileBatchOptions
from .models import Model
from .urls import normalize_url


class ExportSubmission(Model):
    purpose: Literal["read_export"]
    request_ref: str = Field(pattern=r"^[a-f0-9]{64}$")
    idempotency_header: Literal["", "Idempotency-Key", "X-Idempotency-Key"] = ""


class ExportRecipe(Model):
    url: str = Field(min_length=1, max_length=8000)
    adapter: Literal["json_job", "huggingface_parquet"] = "json_job"
    submission: ExportSubmission | None = None
    job_id_path: str = "/id"
    status_path: str = "/status"
    poll_url_path: str = "/status_url"
    poll_url_template: str = Field(default="", max_length=8000)
    ready_values: list[str] = Field(
        default_factory=lambda: ["complete", "completed", "ready", "succeeded"], min_length=1, max_length=30
    )
    pending_values: list[str] = Field(
        default_factory=lambda: ["pending", "queued", "running", "processing"], min_length=1, max_length=30
    )
    failed_values: list[str] = Field(
        default_factory=lambda: ["failed", "error", "cancelled", "canceled", "expired"],
        min_length=1,
        max_length=30,
    )
    files_path: str = "/files"
    partial_files_path: str = "/partial_files"
    file_url_path: str = "/url"
    file_name_path: str = "/name"
    file_size_path: str = "/size"
    file_sha256_path: str = "/sha256"
    empty_is_valid: bool = False
    hf_hub_url: str = "https://huggingface.co/"

    @field_validator("url", "hf_hub_url")
    @classmethod
    def valid_url(cls, value):
        value = normalize_url(value)
        if WRITE.search(value) or "[REDACTED]" in value or "%5bredacted%5d" in value.lower():
            raise ValueError("Export requires an original concrete read URL")
        return value

    @model_validator(mode="after")
    def contract(self):
        for key, value in self.model_dump().items():
            if key.endswith("_path"):
                valid_pointer(value)
        values = self.ready_values + self.pending_values + self.failed_values
        if any(not v or len(v) > 100 for v in values) or len(values) != len(set(values)):
            raise ValueError("Export status sets must be nonempty, bounded and disjoint")
        if self.poll_url_template:
            if self.poll_url_template.count("{job_id}") != 1 or re.search(
                r"[{}]", self.poll_url_template.replace("{job_id}", "")
            ):
                raise ValueError("Poll URL template supports exactly one {job_id} placeholder")
            normalize_url(self.poll_url_template.replace("{job_id}", "example"), self.url)
        if self.adapter == "huggingface_parquet" and self.submission:
            raise ValueError("Hugging Face conversion manifests use GET, not a submit action")
        return self


class ExportOptions(FileBatchOptions):
    requests_dir: str | None = Field(default=None, max_length=4000)
    download_files: bool = True
    attach_status_url: str = Field(default="", max_length=8000)
    initial_retry_at: float = Field(default=0, ge=0)
    poll_interval: float = Field(default=2, ge=0, le=300)
    max_poll_interval: float = Field(default=60, ge=0, le=3600)
    max_polls_per_run: int = Field(default=1, ge=1, le=1000)
    max_polls: int = Field(default=10_000, ge=1, le=1_000_000)
    max_poll_failures: int = Field(default=10, ge=1, le=1000)
    max_response_bytes: int = Field(default=2_000_000, ge=1024, le=20_000_000)
    max_metadata_bytes: int = Field(default=1024**3, ge=1024, le=100 * 1024**3)
    max_record_bytes: int = Field(default=20_000_000, ge=1024, le=100_000_000)

    @field_validator("attach_status_url")
    @classmethod
    def attached(cls, value):
        return ExportRecipe.valid_url(value) if value else value


class ExportRequest(ExportOptions):
    recipe: ExportRecipe
