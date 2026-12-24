"""Explicit limits and local model identities for opt-in rendered canvas capture."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_serializer


class LocalOCRModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=4096)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class CanvasOCR(BaseModel):
    model_config = ConfigDict(extra="forbid")
    detection: LocalOCRModel
    recognition: LocalOCRModel
    max_seconds: float = Field(default=30, ge=0.1, le=300)
    max_regions: int = Field(default=2000, ge=1, le=20000)
    max_text_chars: int = Field(default=100000, ge=1, le=1000000)


class RenderedRegions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    images: bool = True
    svg: bool = True
    backgrounds: bool = False
    viewport: bool = False
    selectors: list[Annotated[str, Field(min_length=1, max_length=1000)]] = Field(
        default_factory=list, max_length=20
    )
    max_candidates_per_frame: int = Field(default=40, ge=1, le=400)
    max_scan_nodes: int = Field(default=10000, ge=1, le=100000)


class VisualCaptureOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ocr: CanvasOCR | None = None
    regions: RenderedRegions | None = None
    max_images: int = Field(default=100, ge=1, le=10000)
    max_canvases_per_frame: int = Field(default=20, ge=1, le=200)
    max_image_pixels: int = Field(default=4_000_000, ge=1, le=40_000_000)
    max_image_bytes: int = Field(default=10_000_000, ge=100, le=100_000_000)
    max_total_bytes: int = Field(default=100_000_000, ge=100, le=1_000_000_000)
    max_capture_seconds: float = Field(default=5, ge=0.1, le=60)

    @model_serializer(mode="wrap")
    def omit_disabled_regions(self, handler):
        value = handler(self)
        if self.regions is None:
            value.pop("regions", None)
        return value


class OCRRegion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str
    confidence: FiniteFloat = Field(ge=0, le=1)
    polygon: list[list[FiniteFloat]] = Field(min_length=4, max_length=4)


class OCRObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: Literal["observed", "partial"]
    regions: list[OCRRegion]
    truncated: bool
    engine: Literal["rapidocr_ppocrv6_small_onnx"]
    versions: dict[str, str]
    models: dict[str, str]
    confidence_is_calibrated: Literal[False]
    structure_verified: Literal[False]


class OCRFailure(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: Literal["failed"]
    reason: str = Field(min_length=1, max_length=200)
    regions: list = Field(max_length=0)


def validate_ocr(value, options):
    """Validate observations and model identity without requiring original model files."""
    if isinstance(value, dict) and value.get("status") == "failed":
        return OCRFailure.model_validate(value).model_dump()
    row = OCRObservation.model_validate(value)
    if (
        row.truncated != (row.status == "partial")
        or row.models != {name: getattr(options, name).sha256 for name in ("detection", "recognition")}
        or set(row.versions) != {"rapidocr", "onnxruntime"}
        or any(not v or len(v) > 100 for v in row.versions.values())
        or len(row.regions) > options.max_regions
        or sum(len(region.text) for region in row.regions) > options.max_text_chars
        or any(len(point) != 2 for region in row.regions for point in region.polygon)
    ):
        raise ValueError("Visual OCR identity, geometry or output bounds changed")
    return row.model_dump()
