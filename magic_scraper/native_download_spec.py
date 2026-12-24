"""Native HTTP download response policy and bounded Retry-After interpretation."""

import math
import random
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Literal
from pydantic import Field
from .models import Model
from .urls import safe_url


class NativeDownloadOptions(Model):
    retry_http: bool = True
    retry_statuses: list[Literal[408, 425, 429, 500, 502, 503, 504]] = Field(
        default_factory=lambda: [429, 503], max_length=7
    )
    retry_transport_errors: bool = True
    max_attempts: int = Field(default=3, ge=1, le=20)
    max_wait_seconds: float = Field(default=0.0, ge=0, le=30)
    max_responses: int = Field(default=10000, ge=1, le=100000)
    max_download_events: int = Field(default=10000, ge=1, le=100000)
    max_header_count: int = Field(default=128, ge=1, le=1000)
    max_header_bytes: int = Field(default=16000, ge=128, le=1000000)
    max_pending_events: int = Field(default=128, ge=1, le=1000)

    def identity(self):
        return {k: v for k, v in self.model_dump().items() if not k.startswith("max_")}


RESPONSE_HEADERS = {
    "content-type",
    "content-length",
    "content-disposition",
    "content-encoding",
    "etag",
    "last-modified",
    "retry-after",
    "location",
    "cf-mitigated",
}
TRANSIENT_ERRORS = {
    "TimedOut",
    "ConnectionClosed",
    "ConnectionReset",
    "ConnectionFailed",
    "InternetDisconnected",
    "NameNotResolved",
}


def response_headers(values, options):
    headers, seen, size = {}, set(), 0
    for index, item in enumerate(values):
        if index >= options.max_header_count:
            return headers, "native_header_count_limit"
        key, value = item["name"].lower(), item["value"]
        if key not in RESPONSE_HEADERS:
            continue
        size += len(key.encode()) + len(value.encode())
        if size > options.max_header_bytes:
            return headers, "native_header_byte_limit"
        if key in seen:
            return headers, "native_duplicate_response_header"
        seen.add(key)
        if key == "location":
            try:
                value = safe_url(value)
            except ValueError:
                value = "[unusable location]"
        headers[key] = value
    return headers, ""


def retry_deadline(headers, attempt, *, now=None, jitter=None):
    now = time.time() if now is None else now
    backoff = min(60, 2 ** min(attempt - 1, 6)) + (random.random() if jitter is None else jitter)
    fallback = now + backoff
    raw = headers.get("retry-after", "").strip()
    if not raw:
        return fallback, "bounded_backoff"
    if raw.isdigit():
        # Preserve an unrepresentable server deadline as an explicit manual hold.
        if len(raw) > 12:
            return None, "retry_after_unrepresentable"
        deadline = now + int(raw)
    else:
        try:
            parsed = parsedate_to_datetime(raw)
            deadline = (
                parsed.replace(tzinfo=timezone.utc).timestamp()
                if parsed.tzinfo is None
                else parsed.timestamp()
            )
        except (TypeError, ValueError, OverflowError, OSError):
            return fallback, "invalid_retry_after_backoff"
    if not math.isfinite(deadline) or deadline > 253402300799:
        return None, "retry_after_unrepresentable"
    return max(fallback, deadline), "retry_after"


class NativeHTTPFailure(Exception):
    def __init__(self, evidence):
        self.evidence = evidence
        super().__init__(evidence["reason"])
