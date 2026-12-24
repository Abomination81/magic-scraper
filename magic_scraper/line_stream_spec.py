"""Stable interpretation contracts for observed newline-delimited response bodies."""

import re
from typing import Literal

from pydantic import Field, field_validator

from .jsonl_spec import JSONLinesRequest
from .models import Model

LINE_PROTOCOLS = {"fetch_ndjson", "fetch_jsonlines"}


class LineLimits(Model):
    line_bytes: int = Field(default=2_000_000, ge=1, le=20_000_000)
    depth: int = Field(default=64, ge=1, le=256)
    tokens: int = Field(default=1_000_000, ge=1, le=10_000_000)
    token_bytes: int = Field(default=1_000_000, ge=1, le=20_000_000)
    bom: Literal["reject", "allow"] = "reject"
    blank_lines: Literal["reject", "preserve"] = "reject"


class LineFraming(LineLimits):
    format: Literal["ndjson", "jsonlines"]


class LineStreamOptions(LineLimits):
    mime_types: dict[str, Literal["ndjson", "jsonlines"]] = Field(
        default_factory=lambda: {"application/x-ndjson": "ndjson", "application/jsonl": "jsonlines"},
        min_length=1,
        max_length=20,
    )

    @field_validator("mime_types")
    @classmethod
    def types(cls, values):
        for value in values:
            if (
                len(value) > 200
                or value != value.lower()
                or not re.fullmatch(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+", value)
                or value == "text/event-stream"
            ):
                raise ValueError("Expected a distinct lowercase line-stream MIME type")
        return values

    def framing(self, format):
        return LineFraming(format=format, **self.model_dump(exclude={"mime_types"})).model_dump()


def line_request(framing):
    value = LineFraming.model_validate(framing)
    return JSONLinesRequest(
        source_dir="stream",
        max_line_bytes=value.line_bytes,
        max_depth=value.depth,
        max_tokens=value.tokens,
        max_token_bytes=value.token_bytes,
        bom=value.bom,
        blank_lines=value.blank_lines,
    )
