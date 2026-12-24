"""Bounded discovery of reusable access paths, without exporting record data."""

from typing import Literal
from pydantic import Field, field_validator
from .models import DiscoveryRequest


class AccessDiscoveryRequest(DiscoveryRequest):
    browser: Literal["auto", "obscura", "chromium"] = "auto"
    verify_fresh: bool = True
    max_seconds: float = Field(default=600, ge=5, le=3600)
    max_requests: int = Field(default=1000, ge=10, le=5000)
    max_total_bytes: int = Field(default=100_000_000, ge=1024, le=200_000_000)
    max_response_bytes: int = Field(default=5_000_000, ge=1024, le=20_000_000)
    timeout: float = Field(default=30, ge=0.1, le=120)
    probe_apis: bool = False
    max_targets: int = Field(default=3, ge=1, le=20)
    max_states: int = Field(default=8, ge=1, le=100)
    max_actions: int = Field(default=24, ge=0, le=500)
    max_action_depth: int = Field(default=3, ge=0, le=10)
    max_sheets: int = Field(default=6, ge=1, le=100)
    max_worksheets: int = Field(default=12, ge=1, le=100)
    max_sources: int = Field(default=8, ge=1, le=100)
    max_tables: int = Field(default=5, ge=1, le=100)
    max_fields: int = Field(default=500, ge=1, le=5000)
    tableau_parameters: dict[str, str | int | float | bool] = Field(default_factory=dict, max_length=20)
    tableau_load_timeout: float = Field(default=180, ge=0.1, le=600)
    tableau_parameter_strategy: Literal["interactive", "initial"] = "interactive"
    follow_links: bool = True
    discover_dialogs: bool = True
    max_dialogs: int = Field(default=2, ge=0, le=10)
    max_dialog_variants: int = Field(default=8, ge=1, le=50)
    probe_enrichment: bool = True
    max_identity_samples: int = Field(default=3, ge=1, le=10)
    max_enrichment_fields: int = Field(default=20, ge=1, le=100)
    probe_schema_fields: bool = True
    max_schema_field_probes: int = Field(default=20, ge=0, le=100)
    probe_selected_marks: bool = True
    probe_readers: bool = True
    probe_vds: bool = True
    max_domain_probes: int = Field(default=4, ge=0, le=30)
    allowed_read_posts: list[str] = Field(default_factory=list, max_length=30)
    form_values: dict[str, list[str]] = Field(default_factory=dict)

    @field_validator("tableau_parameters")
    @classmethod
    def bounded_parameters(cls, value):
        import math

        if any(
            len(k) > 500
            or isinstance(v, str)
            and len(v) > 4000
            or isinstance(v, float)
            and not math.isfinite(v)
            for k, v in value.items()
        ):
            raise ValueError("Tableau parameter value exceeds bounds")
        return value
