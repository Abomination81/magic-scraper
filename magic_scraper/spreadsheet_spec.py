"""Faithful acquired OOXML spreadsheet inventory and cell extraction."""

from pydantic import Field, field_validator
from .models import Model
from .delimited_spec import DelimitedRequest


class SpreadsheetRequest(Model):
    source_dir: str = Field(min_length=1, max_length=4000)
    include: list[str] = Field(default_factory=lambda: ["*"], min_length=1, max_length=100)
    exclude: list[str] = Field(default_factory=list, max_length=100)
    sheets: list[str] = Field(default_factory=lambda: ["*"], min_length=1, max_length=100)
    exclude_sheets: list[str] = Field(default_factory=list, max_length=100)
    batch_items: int = Field(default=256, ge=1, le=1000)
    max_cells_per_run: int = Field(default=1000000, ge=1, le=1000000000)
    max_items_per_run: int = Field(default=5000000, ge=1, le=1000000000)
    max_seconds: float = Field(default=1800, ge=0.01, le=86400)
    max_validation_seconds: float = Field(default=600, ge=0.01, le=86400)
    max_files: int = Field(default=100000, ge=1, le=2000000)
    max_input_bytes: int = Field(default=100 * 1024**3, ge=1, le=10 * 1024**4)
    max_output_bytes: int = Field(default=100 * 1024**3, ge=1, le=10 * 1024**4)
    max_metadata_bytes: int = Field(default=4000000, ge=1024, le=50000000)
    max_record_bytes: int = Field(default=4000000, ge=128, le=50000000)
    max_batch_bytes: int = Field(default=8000000, ge=128, le=100000000)
    max_central_directory_bytes: int = Field(default=8 * 1024**2, ge=65558, le=256 * 1024**2)
    max_parts: int = Field(default=100000, ge=1, le=2000000)
    max_part_bytes: int = Field(default=1024**3, ge=1, le=100 * 1024**3)
    max_expanded_bytes: int = Field(default=100 * 1024**3, ge=1, le=10 * 1024**4)
    max_xml_bytes: int = Field(default=1024**3, ge=1, le=100 * 1024**3)
    max_xml_token_bytes: int = Field(default=4000000, ge=128, le=50000000)
    max_xml_depth: int = Field(default=100, ge=2, le=1000)
    max_sheets: int = Field(default=10000, ge=1, le=1000000)

    @field_validator("include", "exclude", "sheets", "exclude_sheets")
    @classmethod
    def patterns(cls, values):
        return DelimitedRequest.patterns(values)

    def identity(self):
        return {
            k: v
            for k, v in self.model_dump().items()
            if not k.startswith("max_") and k not in {"source_dir", "batch_items"}
        }


class SpreadsheetProblem(Exception):
    """A bounded stop or unsupported/corrupt workbook that preserves committed input."""


def named_spreadsheet(name, content_type=""):
    return name.lower().endswith((".xlsx", ".xlsm", ".xltx", ".xltm")) or content_type.lower().split(";", 1)[
        0
    ] in {
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.ms-excel.sheet.macroenabled.12",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.template",
        "application/vnd.ms-excel.template.macroenabled.12",
    }
