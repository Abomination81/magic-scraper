"""Bounded observations of individual stream connections, never replay grants."""

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field


class StreamObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    codec: Literal[1] = 1
    protocol: Literal["sse", "websocket", "fetch_sse", "fetch_ndjson", "fetch_jsonlines"]
    connection: str = Field(min_length=1, max_length=256)
    context_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    observation_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    url_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    request_body_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    request_identity: Literal["url_and_body_hashes", "url_hash", "endpoint_only"] = "endpoint_only"
    method: str = Field(max_length=32)
    status: int | None = None
    target_id: str = Field(default="", max_length=256)
    frame_id: str = Field(default="", max_length=256)
    action_id: str = Field(default="", max_length=256)
    network_request_id: str = Field(default="", max_length=256)
    first_ordinal: int = Field(ge=1)
    last_ordinal: int = Field(ge=1)
    messages: int = Field(default=0, ge=0)
    json_values: int = Field(default=0, ge=0)
    non_json_messages: int = Field(default=0, ge=0)
    blank_lines: int = Field(default=0, ge=0)
    binary_messages: int = Field(default=0, ge=0)
    sent_messages: int = Field(default=0, ge=0)
    payload_bytes: int = Field(default=0, ge=0)
    field_path_format: Literal["json_pointer"] = "json_pointer"
    field_summary_truncated: bool = False
    end_reason: str = Field(default="", max_length=256)
    source_complete: bool | None = None
    framing_failure: str = Field(default="", max_length=256)
    unframed_bytes: int | None = Field(default=None, ge=0)
    unfinished_event: bool | None = None
    response_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    response_bytes: int | None = Field(default=None, ge=0)
    remote_completeness: Literal["not_established"] = "not_established"
    replay: Literal["saved_observation_only"] = "saved_observation_only"
    journal: Literal["events.sqlite3"] = "events.sqlite3"


class StreamCatalogState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    codec: Literal[1] = 1
    entries: int = Field(ge=0)
    chain: str = Field(pattern=r"^(?:[a-f0-9]{64})?$")
    capacity: int = Field(ge=0, le=2000)
    omitted_connections: int = Field(ge=0)
