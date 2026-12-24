"""Explicit bounded observation windows and exact outbound socket read contracts."""

from typing import Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import Field, field_validator, model_serializer
from .models import Model
from .line_stream_spec import LineStreamOptions
from .urls import normalize_url


def socket_urls(value):
    if any(ord(c) < 32 for c in value):
        raise ValueError("Socket URL contains control characters")
    p = urlsplit(value)
    if p.scheme not in {"ws", "wss"} or p.fragment:
        raise ValueError("Expected a ws/wss URL without a fragment")
    http = normalize_url(
        urlunsplit(("https" if p.scheme == "wss" else "http", p.netloc, p.path, p.query, ""))
    )
    return ("wss" if http.startswith("https:") else "ws") + http[http.index(":") :], http


class SocketRead(Model):
    url: str = Field(max_length=8000)
    read_only: Literal[True]
    protocol_sha256: list[str] = Field(default_factory=list, max_length=20)
    message_sha256: list[str] = Field(default_factory=list, max_length=100)
    message_encoding: Literal["utf8", "binary"] = "utf8"
    max_sends: int = Field(default=1, ge=0, le=1000)

    @field_validator("url")
    @classmethod
    def endpoint(cls, value):
        return socket_urls(value)[0]

    @field_validator("message_sha256", "protocol_sha256")
    @classmethod
    def hashes(cls, values):
        import re

        if any(not re.fullmatch(r"[a-f0-9]{64}", v) for v in values):
            raise ValueError("Socket read messages require exact SHA-256 values")
        return values


class FetchStreamOptions(Model):
    # Framing bounds are part of the saved interpretation contract. Other
    # ceilings may be raised without changing the identity of a completed run.
    line_bytes: int = Field(default=65536, ge=1, le=20_000_000)
    event_bytes: int = Field(default=2_000_000, ge=1, le=20_000_000)
    json_lines: LineStreamOptions | None = None
    max_chunk_bytes: int = Field(default=65536, ge=1, le=2_000_000)
    max_chunks: int = Field(default=100000, ge=1, le=10_000_000)
    max_bytes: int = Field(default=128 * 1024**2, ge=1, le=10 * 1024**3)
    max_storage_bytes: int = Field(default=256 * 1024**2, ge=1024, le=20 * 1024**3)
    max_pending_bytes: int = Field(default=4 * 1024**2, ge=1, le=100 * 1024**2)
    max_pending_events: int = Field(default=128, ge=1, le=10000)
    max_observer_seconds: float = Field(default=5, ge=0.1, le=60)

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        if self.json_lines is None:
            value.pop("json_lines", None)
        return value


class EventCaptureOptions(Model):
    window_seconds: float = Field(default=1, ge=0.1, le=300)
    fetch_streams: FetchStreamOptions | None = None
    socket_reads: list[SocketRead] = Field(default_factory=list, max_length=100)
    max_connections: int = Field(default=100, ge=1, le=10000)
    max_active_connections: int = Field(default=8, ge=1, le=100)
    max_messages: int = Field(default=100000, ge=1, le=10000000)
    max_message_bytes: int = Field(default=2_000_000, ge=1, le=20_000_000)
    max_total_bytes: int = Field(default=128 * 1024**2, ge=1, le=10 * 1024**3)
    max_storage_bytes: int = Field(default=256 * 1024**2, ge=1024, le=20 * 1024**3)
    max_validation_seconds: float = Field(default=60, ge=0.01, le=3600)
    max_links: int = Field(default=10000, ge=0, le=1000000)

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        if self.fetch_streams is None:
            value.pop("fetch_streams", None)
        return value

    @field_validator("socket_reads")
    @classmethod
    def unique_reads(cls, values):
        keys = [(v.url, tuple(v.protocol_sha256)) for v in values]
        if len(keys) != len(set(keys)):
            raise ValueError("Duplicate socket read contract")
        return values
