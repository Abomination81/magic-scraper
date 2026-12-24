"""Contracts for discovery-to-acquisition workflows."""

from typing import Literal

from pydantic import Field, model_validator, model_serializer

from .file_batch import FileBatchOptions
from .frontier_spec import FrontierRequest
from .harvest import HarvestOptions
from .models import Model
from .parquet import ParquetRequest
from .delimited_spec import DelimitedRequest
from .spreadsheet_spec import SpreadsheetRequest
from .archive_spec import ArchiveRequest
from .jsonl_spec import JSONLinesRequest
from .jsondoc_spec import JSONDocumentRequest
from .pdf_spec import PDFRequest
from .export_spec import ExportRecipe, ExportOptions
from .captures import CaptureImport
from .explore import ExploreRequest
from .acquisition_hub import AcquisitionHubPolicy
from .acquisition_arcgis import AcquisitionArcGISPolicy
from .acquisition_tableau import AcquisitionTableauPolicy


class AcquisitionPDFOptions(PDFRequest):
    # The orchestrator owns the source; an option cannot redirect extraction elsewhere.
    source_dir: Literal[""] = ""


class AcquisitionParquetOptions(ParquetRequest):
    source_dir: Literal[""] = ""


class AcquisitionDelimitedOptions(DelimitedRequest):
    source_dir: Literal[""] = ""


class AcquisitionSpreadsheetOptions(SpreadsheetRequest):
    source_dir: Literal[""] = ""


class AcquisitionArchiveOptions(ArchiveRequest):
    source_dir: Literal[""] = ""
    nested_depth: int = Field(default=1, ge=1, le=10)


class AcquisitionJSONLinesOptions(JSONLinesRequest):
    source_dir: Literal[""] = ""


class AcquisitionJSONDocumentOptions(JSONDocumentRequest):
    source_dir: Literal[""] = ""


class AcquisitionRequest(Model):
    discovery: FrontierRequest
    hub: AcquisitionHubPolicy | None = None
    arcgis: AcquisitionArcGISPolicy | None = None
    tableau: AcquisitionTableauPolicy | None = None
    delimited: AcquisitionDelimitedOptions | None = None
    spreadsheet: AcquisitionSpreadsheetOptions | None = None
    archive: AcquisitionArchiveOptions | None = None
    jsonlines: AcquisitionJSONLinesOptions | None = None
    jsondocuments: AcquisitionJSONDocumentOptions | None = None

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        if self.hub is None:
            value.pop("hub", None)
        if self.arcgis is None:
            value.pop("arcgis", None)
        if self.tableau is None:
            value.pop("tableau", None)
        if self.delimited is None:
            value.pop("delimited", None)
        if self.spreadsheet is None:
            value.pop("spreadsheet", None)
        if self.archive is None:
            value.pop("archive", None)
        if self.jsonlines is None:
            value.pop("jsonlines", None)
        if self.jsondocuments is None:
            value.pop("jsondocuments", None)
        return value

    harvest: HarvestOptions = Field(default_factory=HarvestOptions)
    downloads: FileBatchOptions = Field(default_factory=FileBatchOptions)
    documents: AcquisitionPDFOptions = Field(default_factory=AcquisitionPDFOptions)
    parquet: AcquisitionParquetOptions = Field(default_factory=AcquisitionParquetOptions)
    exports: list[ExportRecipe] = Field(default_factory=list, max_length=100)
    export_options: ExportOptions = Field(default_factory=ExportOptions)
    capture_imports: list[CaptureImport] = Field(default_factory=list, max_length=1000)
    browser_jobs: list[ExploreRequest] = Field(default_factory=list, max_length=30)
    collect_apis: bool = True
    download_files: bool = True
    extract_pdf: bool = True
    extract_parquet: bool = True
    follow_record_links: bool = True
    retry_failed: bool = False
    max_stages_per_run: int = Field(default=30, ge=1, le=100_000)
    max_jobs: int = Field(default=10_000, ge=1, le=1_000_000)
    max_requests: int = Field(default=3000, ge=1, le=1_000_000)
    max_total_bytes: int = Field(default=1024**3, ge=1024, le=10 * 1024**4)
    max_seconds: float = Field(default=1800, ge=0.1, le=86400)
    max_validation_seconds: float = Field(default=600, ge=0.01, le=86400)
    max_checkpoint_bytes: int = Field(default=1024**3, ge=1024, le=100 * 1024**3)
    max_record_bytes: int = Field(default=20_000_000, ge=1024, le=100_000_000)
    max_snapshot_bytes: int = Field(default=10 * 1024**3, ge=1024, le=10 * 1024**4)
    max_snapshot_total_bytes: int = Field(default=100 * 1024**3, ge=1024, le=10 * 1024**4)
    max_line_bytes: int = Field(default=5_000_000, ge=128, le=50_000_000)
    max_links_per_stage: int = Field(default=100_000, ge=1, le=10_000_000)

    def runnable_spec(self):
        """Preserve omitted/inherited options when saving a request for another invocation."""
        return self.model_dump(mode="json", exclude_unset=True)

    @model_validator(mode="after")
    def shared_scope(self):
        if self.jsondocuments is not None and not self.download_files:
            raise ValueError("JSON document acquisition requires download_files")
        if self.jsonlines is not None and not self.download_files:
            raise ValueError("JSONL acquisition requires download_files")
        if self.archive is not None and not self.download_files:
            raise ValueError("Archive acquisition requires download_files")
        if self.spreadsheet is not None and not self.download_files:
            raise ValueError("Spreadsheet acquisition requires download_files")
        if self.delimited is not None and not self.download_files:
            raise ValueError("Delimited file acquisition requires download_files")
        if self.discovery.tableau_origins and (
            self.tableau is None
            or self.discovery.tableau_origins != self.tableau.origins
            or not self.collect_apis
        ):
            raise ValueError("discovery.tableau_origins requires the matching enabled Tableau policy")
        if self.discovery.hub_origins and (
            self.hub is None or self.discovery.hub_origins != self.hub.origins or not self.download_files
        ):
            raise ValueError("discovery.hub_origins requires the matching enabled acquisition Hub policy")
        # Scope and credentials come from one place. Reject contradictory nested grants.
        for name in ("harvest", "downloads", "export_options"):
            options = getattr(self, name)
            for key in ("access_profile", "profiles_dir", "allowed_hosts", "allow_private", "respect_robots"):
                if key in options.model_fields_set and getattr(options, key) != getattr(self.discovery, key):
                    raise ValueError(f"{name}.{key} must match discovery.{key}; scope is shared")
        for options in self.browser_jobs:
            if options.capture_browser_files and not self.download_files:
                raise ValueError("Browser file capture requires download_files")
            for key in ("access_profile", "profiles_dir", "allowed_hosts", "allow_private", "respect_robots"):
                if key in options.model_fields_set and getattr(options, key) != getattr(self.discovery, key):
                    raise ValueError(f"browser_jobs.{key} must match discovery.{key}; scope is shared")
        return self


def semantic(value):
    """Resource additions and execution ceilings may change within the same generation."""
    if isinstance(value, dict):
        from .frontier import EXECUTION

        return {
            key: {k: v for k, v in child.items() if k not in EXECUTION}
            if key == "discovery"
            else semantic(child)
            for key, child in value.items()
            if not key.startswith("max_")
            and key
            not in {
                "retry_failed",
                "timeout",
                "worker_timeout",
                "delay",
                "resources",
                "imports",
                "exports",
                "export_options",
                "capture_imports",
                "browser_jobs",
                "session_repair",
                "session_repairs",
                "derive_reader_probes",
            }
        }
    if isinstance(value, list):
        return [semantic(child) for child in value]
    return value
