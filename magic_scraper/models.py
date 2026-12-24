"""Public contracts. Evidence state is deliberately separate from HTTP success."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer, model_validator
from .urls import normalize_url
from .stream_catalog_spec import StreamObservation


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Action(Model):
    kind: Literal["click", "fill", "select", "press", "wait_for", "scroll"]
    selector: str = Field(default="", max_length=1000)
    value: str = Field(default="", max_length=4000)


class DiscoveryRequest(Model):
    requests_dir: str | None = Field(default=None, max_length=4000)
    access_profile: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
    profiles_dir: str | None = Field(default=None, max_length=4000)
    url: str = Field(max_length=8000)
    seed_urls: list[str] = Field(default_factory=list, max_length=30)
    allowed_hosts: list[str] = Field(default_factory=list, max_length=30)
    max_pages: int = Field(default=30, ge=1, le=1000)
    max_depth: int = Field(default=3, ge=0, le=12)
    max_requests: int = Field(default=100, ge=1, le=5000)
    max_assets: int = Field(default=30, ge=0, le=500)
    max_operations: int = Field(default=100, ge=1, le=2000)
    max_browser_pages: int = Field(default=3, ge=1, le=20)
    max_response_bytes: int = Field(default=2_000_000, ge=1024, le=20_000_000)
    max_total_bytes: int = Field(default=30_000_000, ge=1024, le=200_000_000)
    timeout: float = Field(default=10, ge=0.1, le=60)
    delay: float = Field(default=0.1, ge=0, le=30)
    respect_robots: bool = True
    allow_private: bool = False
    probe_apis: bool = True
    browser: Literal["off", "obscura", "chromium", "auto"] = "off"
    actions: list[Action] = Field(default_factory=list, max_length=30)

    @field_validator("url")
    @classmethod
    def valid_url(cls, value):
        return normalize_url(value)

    @field_validator("seed_urls")
    @classmethod
    def valid_seeds(cls, values):
        return [normalize_url(v) for v in values]

    @field_validator("allowed_hosts")
    @classmethod
    def valid_hosts(cls, values):
        for v in values:
            if not v or any(c in v for c in "/@?#* \\"):
                raise ValueError("allowed_hosts must contain exact hostnames, optionally with ports")
        return [v.lower() for v in values]


class RecoveryRequest(DiscoveryRequest):
    title: str = Field(default="", max_length=300)
    publisher: str = Field(default="", max_length=300)
    required_fields: list[str] = Field(default_factory=list, max_length=40)
    candidate_urls: list[str] = Field(default_factory=list, max_length=30)
    search: bool = True
    max_candidates: int = Field(default=10, ge=1, le=30)

    @field_validator("candidate_urls")
    @classmethod
    def valid_candidates(cls, values):
        return [normalize_url(v) for v in values]

    @field_validator("required_fields")
    @classmethod
    def valid_fields(cls, values):
        if any(not v.strip() or len(v) > 100 for v in values):
            raise ValueError("required fields must be nonempty names of at most 100 characters")
        return list(dict.fromkeys(v.strip() for v in values))


class Evidence(Model):
    id: str
    source_url: str
    method: str
    locator: str = ""
    excerpt: str = ""
    content_hash: str = ""
    observed_at: str = Field(default_factory=utcnow)


class Node(Model):
    id: str
    kind: str
    url: str
    label: str = ""
    state: Literal["candidate", "observed", "validated", "stale"] = "candidate"
    evidence_ids: list[str] = Field(default_factory=list)
    attributes: dict[str, Any] = Field(default_factory=dict)


class Edge(Model):
    source: str
    target: str
    relation: str
    evidence_ids: list[str] = Field(default_factory=list)


class ApiOperation(Model):
    request_ref: str = ""
    id: str
    url: str
    method: str = "GET"
    operation_name: str = ""
    query_parameters: list[str] = Field(default_factory=list)
    body_fields: list[str] = Field(default_factory=list)
    state: Literal["candidate", "observed", "validated"] = "candidate"
    sources: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    response_fields: list[str] = Field(default_factory=list)
    populated_fields: list[str] = Field(default_factory=list)
    record_count_observed: int = 0
    row_path: str = ""
    response_kind: Literal["unknown", "records", "object", "application_state", "empty", "stream"] = "unknown"
    stream: StreamObservation | None = None
    pagination_hints: list[str] = Field(default_factory=list)
    status_code: int | None = None
    reason: str = ""
    unresolved: bool = False
    effect: Literal["read", "unknown", "write"] = "unknown"
    request_shape: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def stream_kind(self):
        if (self.stream is not None) != (self.response_kind == "stream"):
            raise ValueError("Stream response requires its observation descriptor")
        return self

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        if self.stream is None:
            value.pop("stream", None)
        return value


class Observation(Model):
    requested_url: str
    url: str
    status_code: int | None = None
    # Diagnostic only. An interrupted 404/410 must never establish that site rules are absent.
    incomplete_status_code: int | None = Field(default=None, exclude=True)
    headers: dict[str, str] = Field(default_factory=dict)
    body: str = Field(default="", exclude=True)
    body_bytes: bytes = Field(default=b"", exclude=True)
    request_header_pairs: list[tuple[str, str]] = Field(default_factory=list, exclude=True)
    response_header_pairs: list[tuple[str, str]] = Field(default_factory=list, exclude=True)
    content_hash: str = ""
    size: int = 0
    state: str = "unknown"
    error: str = ""
    redirects: list[str] = Field(default_factory=list)
    engine: str = "httpx"
    truncated: bool = False
