"""Explicit, lossless delimited-file extraction contracts."""

import codecs
from typing import Literal
from pydantic import Field, field_validator, model_serializer
from .models import Model


class DelimitedRequest(Model):
    url_names: bool = False

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        if not self.url_names:
            value.pop("url_names", None)
        return value

    source_dir: str = Field(min_length=1, max_length=4000)
    include: list[str] = Field(default_factory=lambda: ["*"], min_length=1, max_length=100)
    exclude: list[str] = Field(default_factory=list, max_length=100)
    delimiter: Literal["auto", ",", "\t", ";", "|"] = "auto"
    encoding: str = Field(default="auto", min_length=1, max_length=100)
    header: Literal["preserve", "first_row"] = "preserve"
    quotechar: str = Field(default='"', min_length=1, max_length=1)
    escapechar: str | None = Field(default=None, min_length=1, max_length=1)
    doublequote: bool = True
    sample_rows: int = Field(default=50, ge=2, le=10000)
    sample_chars: int = Field(default=256000, ge=128, le=20000000)
    batch_rows: int = Field(default=256, ge=1, le=10000)
    max_rows_per_run: int = Field(default=1000000, ge=1, le=1000000000)
    max_seconds: float = Field(default=1800, ge=0.01, le=86400)
    max_validation_seconds: float = Field(default=600, ge=0.01, le=86400)
    max_files: int = Field(default=100000, ge=1, le=2000000)
    max_input_bytes: int = Field(default=100 * 1024**3, ge=1, le=10 * 1024**4)
    max_output_bytes: int = Field(default=100 * 1024**3, ge=1, le=10 * 1024**4)
    max_metadata_bytes: int = Field(default=2000000, ge=1024, le=20000000)
    max_record_bytes: int = Field(default=2000000, ge=128, le=20000000)
    max_record_chars: int = Field(default=2000000, ge=1, le=20000000)
    max_field_chars: int = Field(default=1000000, ge=1, le=20000000)
    max_columns: int = Field(default=10000, ge=1, le=1000000)
    max_batch_bytes: int = Field(default=4000000, ge=128, le=100000000)

    @field_validator("encoding")
    @classmethod
    def known_encoding(cls, value):
        if value == "auto":
            return value
        try:
            name = codecs.lookup(value).name
        except LookupError as exc:
            raise ValueError("Unknown text encoding") from exc
        if name not in {
            "utf-8",
            "utf-8-sig",
            "utf-16",
            "utf-16-le",
            "utf-16-be",
            "utf-32",
            "utf-32-le",
            "utf-32-be",
            "ascii",
            "iso8859-1",
            "cp1252",
        }:
            raise ValueError("Choose a supported text encoding; decoding is always strict")
        return name

    @field_validator("include", "exclude")
    @classmethod
    def patterns(cls, values):
        if any(not v or len(v) > 1000 for v in values):
            raise ValueError("Selection patterns must be nonempty and bounded")
        return values

    @field_validator("quotechar", "escapechar")
    @classmethod
    def character(cls, value):
        if value in {"\n", "\r", "\0"}:
            raise ValueError("Quote/escape characters cannot be newline or NUL")
        return value


class DelimitedProblem(Exception):
    """An unresolved parser decision or a bounded, resumable stop."""


def named_delimited(name, content_type=""):
    return name.lower().endswith((".csv", ".tsv", ".tab")) or content_type.lower().split(";", 1)[0] in {
        "text/csv",
        "application/csv",
        "text/tab-separated-values",
    }
