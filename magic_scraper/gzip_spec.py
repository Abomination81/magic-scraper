"""Opt-in gzip interpretation and logical work limits."""

from pydantic import Field, field_validator
from .models import Model


class GzipOptions(Model):
    logical_name: str = Field(default="", max_length=4000)
    allow_zero_padding: bool = True
    max_members: int = Field(default=10000, ge=1, le=1000000)
    max_header_bytes: int = Field(default=65536, ge=10, le=1000000)
    max_metadata_bytes: int = Field(default=4000000, ge=1024, le=20000000)
    max_padding_bytes: int = Field(default=1048576, ge=0, le=1000000000)

    @field_validator("logical_name")
    @classmethod
    def valid_name(cls, value):
        if value:
            from .archive_zip import member_name
            from .archive_spec import ArchiveProblem

            try:
                canonical = member_name(value)
            except ArchiveProblem as exc:
                raise ValueError("Gzip logical_name must stay within the member namespace") from exc
            if canonical != value or value.endswith("/"):
                raise ValueError("Gzip logical_name must be a canonical file name")
        return value

    def identity(self):
        return {k: v for k, v in self.model_dump().items() if not k.startswith("max_")}


def named_gzip(name, content_type=""):
    return name.lower().endswith((".gz", ".gzip", ".tgz")) or content_type.lower().split(";", 1)[0] in {
        "application/gzip",
        "application/x-gzip",
    }


def selected_gzip(options, name, content_type="", magic=b""):
    return options is not None and (named_gzip(name, content_type) or magic.startswith(b"\x1f\x8b\x08"))
