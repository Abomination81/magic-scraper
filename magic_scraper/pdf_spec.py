"""Typed PDF acquisition-to-extraction contracts."""

from typing import Literal
from pathlib import Path
from pydantic import Field, field_validator, model_serializer
from .models import Model
from .parquet import ParquetRequest


class PDFRequest(Model):
    source_dir: str = Field(min_length=1, max_length=4000)
    include: list[str] = Field(default_factory=lambda: ["*"], min_length=1, max_length=100)
    exclude: list[str] = Field(default_factory=list, max_length=100)
    ocr: Literal["auto", "always", "never"] = "auto"
    retain_previews: bool = True
    language: str = Field(default="eng", pattern=r"^[A-Za-z0-9_]+(?:\+[A-Za-z0-9_]+)*$", max_length=100)
    tables: Literal["layout", "lines", "text", "off"] = "layout"
    docling_models_dir: str | None = Field(default=None, max_length=4000)
    ocr_psm: int = Field(default=11, ge=3, le=13)
    min_ocr_confidence: float = Field(default=60, ge=0, le=100)
    dpi: int = Field(default=200, ge=72, le=400)
    min_native_chars: int = Field(default=40, ge=0, le=1000)
    image_ocr_fraction: float = Field(default=0.05, ge=0, le=1)
    vector_ocr_threshold: int = Field(default=100, ge=1, le=100_000)
    retry_failed: bool = False
    max_units_per_run: int = Field(default=100, ge=1, le=100_000)
    max_units: int = Field(default=1_000_000, ge=1, le=10_000_000)
    max_seconds: float = Field(default=1800, ge=0.01, le=86400)
    worker_timeout: float = Field(default=120, ge=0.1, le=1800)
    max_validation_seconds: float = Field(default=600, ge=0.01, le=86400)
    max_files: int = Field(default=100_000, ge=1, le=2_000_000)
    max_input_bytes: int = Field(default=100 * 1024**3, ge=1, le=10 * 1024**4)
    max_output_bytes: int = Field(default=100 * 1024**3, ge=1, le=10 * 1024**4)
    max_metadata_bytes: int = Field(default=5_000_000, ge=1024, le=50_000_000)
    max_record_bytes: int = Field(default=5_000_000, ge=128, le=50_000_000)
    max_blob_bytes: int = Field(default=64 * 1024**2, ge=1, le=1024**3)
    max_unit_bytes: int = Field(default=128 * 1024**2, ge=1, le=2 * 1024**3)
    max_pages: int = Field(default=100_000, ge=1, le=1_000_000)
    max_embedded_files: int = Field(default=10_000, ge=0, le=100_000)
    max_words_per_page: int = Field(default=20_000, ge=1, le=200_000)
    max_cells_per_page: int = Field(default=20_000, ge=1, le=200_000)
    max_images_per_page: int = Field(default=1000, ge=1, le=10_000)
    max_image_pixels: int = Field(default=50_000_000, ge=100, le=500_000_000)
    max_render_pixels: int = Field(default=12_000_000, ge=100, le=100_000_000)

    @model_serializer(mode="wrap")
    def omit_legacy_preview_default(self, handler):
        value = handler(self)
        if self.retain_previews:
            value.pop("retain_previews", None)
        return value

    @field_validator("include", "exclude")
    @classmethod
    def patterns(cls, values):
        return ParquetRequest.patterns(values)

    @field_validator("docling_models_dir")
    @classmethod
    def model_path(cls, value):
        return str(Path(value).expanduser().absolute()) if value else None

    def identity(self):
        return {
            "codec": 1,
            "engine": "pymupdf-2.0",
            **{
                k: v
                for k, v in self.model_dump().items()
                if not k.startswith("max_") and k not in ("retry_failed", "worker_timeout")
            },
        }
