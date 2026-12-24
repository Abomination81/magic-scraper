"""Selection and resource contracts for ZIP and opt-in gzip/TAR containers."""

from pydantic import Field, field_validator, model_serializer
from .models import Model
from .delimited_spec import DelimitedRequest
from .gzip_spec import GzipOptions, named_gzip
from .tar_spec import TarOptions, named_tar


class ArchiveRequest(Model):
    gzip: GzipOptions | None = None
    tar: TarOptions | None = None
    source_dir: str = Field(min_length=1, max_length=4000)
    include: list[str] = Field(default_factory=lambda: ["*"], min_length=1, max_length=100)
    exclude: list[str] = Field(default_factory=list, max_length=100)
    members: list[str] = Field(default_factory=lambda: ["*"], min_length=1, max_length=100)
    exclude_members: list[str] = Field(default_factory=list, max_length=100)
    require_members: bool = True
    retry_failed: bool = False
    max_files: int = Field(default=100000, ge=1, le=2000000)
    max_archives_per_run: int = Field(default=100, ge=1, le=100000)
    max_members: int = Field(default=100000, ge=1, le=2000000)
    max_total_members: int = Field(default=1000000, ge=1, le=10000000)
    max_inventory_bytes: int = Field(default=1024**3, ge=1024, le=100 * 1024**3)
    max_members_per_run: int = Field(default=10000, ge=1, le=2000000)
    max_input_bytes: int = Field(default=100 * 1024**3, ge=1, le=10 * 1024**4)
    max_output_bytes: int = Field(default=100 * 1024**3, ge=1, le=10 * 1024**4)
    max_member_bytes: int = Field(default=10 * 1024**3, ge=1, le=10 * 1024**4)
    max_expanded_bytes: int = Field(default=100 * 1024**3, ge=1, le=10 * 1024**4)
    max_expanded_bytes_per_run: int = Field(default=10 * 1024**3, ge=1, le=10 * 1024**4)
    max_compression_ratio: float = Field(default=1000.0, ge=1, le=10000000)
    max_central_directory_bytes: int = Field(default=16 * 1024**2, ge=65558, le=256 * 1024**2)
    max_metadata_bytes: int = Field(default=4000000, ge=1024, le=20000000)
    max_seconds: float = Field(default=1800.0, ge=0.01, le=86400)
    max_validation_seconds: float = Field(default=600.0, ge=0.01, le=86400)

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        if self.gzip is None:
            value.pop("gzip", None)
        if self.tar is None:
            value.pop("tar", None)
        return value

    @field_validator("include", "exclude", "members", "exclude_members")
    @classmethod
    def patterns(cls, values):
        return DelimitedRequest.patterns(values)

    def identity(self):
        value = {
            k: v
            for k, v in self.model_dump().items()
            if not k.startswith("max_") and k not in {"source_dir", "retry_failed"}
        }
        if self.gzip is not None:
            value["gzip"] = self.gzip.identity()
        if self.tar is not None:
            value["tar"] = self.tar.identity()
        return value


class ArchiveProblem(Exception):
    pass


def named_archive(name, content_type="", gzip=None, tar=None):
    return (
        name.lower().endswith(".zip")
        or content_type.lower().split(";", 1)[0]
        in {
            "application/zip",
            "application/x-zip-compressed",
        }
        or gzip is not None
        and named_gzip(name, content_type)
        or tar is not None
        and named_tar(name, content_type)
    )
