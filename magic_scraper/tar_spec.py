"""Opt-in TAR interpretation and bounded structural scanning."""

from typing import Literal
from pydantic import Field
from .models import Model


class TarOptions(Model):
    duplicate_names: Literal["preserve", "reject"] = "preserve"
    name_encoding: Literal["utf-8", "latin-1"] = "utf-8"
    require_zero_member_padding: bool = True
    max_headers: int = Field(default=200000, ge=1, le=10000000)
    max_extension_bytes: int = Field(default=1048576, ge=1, le=20000000)
    max_total_extension_bytes: int = Field(default=16 * 1024**2, ge=1, le=1024**3)
    max_pending_extensions: int = Field(default=1000, ge=1, le=100000)
    max_pax_fields: int = Field(default=10000, ge=1, le=1000000)
    max_tail_bytes: int = Field(default=1048576, ge=0, le=1024**3)
    max_index_bytes: int = Field(default=512 * 1024**2, ge=65536, le=100 * 1024**3)
    max_scan_bytes_per_run: int = Field(default=100 * 1024**3, ge=1, le=10 * 1024**4)

    def identity(self):
        return {k: v for k, v in self.model_dump().items() if not k.startswith("max_")}


def named_tar(name, content_type=""):
    return name.lower().endswith(".tar") or content_type.lower().split(";", 1)[0] in {
        "application/x-tar",
        "application/tar",
    }


def selected_tar(options, name, content_type="", magic=b""):
    return options is not None and (
        named_tar(name, content_type) or len(magic) >= 512 and magic[257:263] in (b"ustar\0", b"ustar ")
    )
