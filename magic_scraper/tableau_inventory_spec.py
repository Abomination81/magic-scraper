"""Bounded native inventory requests and explicit reader-selection policy."""

from typing import Literal

from pydantic import Field, field_validator

from .harvest import HarvestRequest
from .models import Model


class TableauInventoryPolicy(Model):
    modes: list[Literal["summary", "underlying", "datasource"]] = Field(
        default_factory=lambda: ["summary"], min_length=1, max_length=3
    )
    sheets: list[str] = Field(default_factory=lambda: ["*"], min_length=1, max_length=100)
    worksheets: list[str] = Field(default_factory=lambda: ["*"], min_length=1, max_length=100)
    include_domains: bool = True
    max_sheets: int = Field(default=1000, ge=1, le=100_000)
    max_worksheets: int = Field(default=10_000, ge=1, le=1_000_000)
    max_datasources: int = Field(default=1000, ge=1, le=100_000)
    max_tables: int = Field(default=10_000, ge=1, le=1_000_000)
    max_domain_values: int = Field(default=2000, ge=1, le=100_000)
    max_operations: int = Field(default=100_000, ge=1, le=1_000_000)
    max_record_bytes: int = Field(default=20_000_000, ge=1024, le=100_000_000)
    max_checkpoint_bytes: int = Field(default=1024**3, ge=1024, le=100 * 1024**3)
    max_validation_seconds: float = Field(default=300, ge=0.01, le=86400)

    @field_validator("sheets", "worksheets")
    @classmethod
    def patterns(cls, values):
        if any(not v or len(v) > 1000 for v in values):
            raise ValueError("Tableau selectors require bounded nonempty glob patterns")
        return list(dict.fromkeys(values))

    @field_validator("modes")
    @classmethod
    def unique_modes(cls, values):
        return sorted(set(values))

    def semantic(self):
        return self.model_dump(exclude={k for k in type(self).model_fields if k.startswith("max_")})


class TableauInventoryRequest(HarvestRequest):
    inventory: TableauInventoryPolicy = Field(default_factory=TableauInventoryPolicy)
