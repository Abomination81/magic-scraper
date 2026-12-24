"""Spec-based acquisition, extraction and reconciliation jobs."""

import asyncio
import json
from pathlib import Path

from ..acquisition import acquire_site
from ..acquisition_spec import AcquisitionRequest
from ..adaptive import AdaptiveRequest, harvest_adaptive
from ..archives import ArchiveRequest, extract_archives
from ..artifacts import atomic_write
from ..attachments import AttachmentRequest, harvest_attachments
from ..batch_spec import read_json
from ..delimited import DelimitedRequest, extract_delimited
from ..documents import extract_documents
from ..export_spec import ExportRequest
from ..exports import harvest_export
from ..frontier import crawl_resources
from ..frontier_spec import FrontierRequest
from ..hub import HubRequest, harvest_hub
from ..jsondoc import JSONDocumentRequest, extract_jsondocuments
from ..jsonl import JSONLinesRequest, extract_jsonlines
from ..parquet import ParquetRequest, extract_parquet
from ..pdf_spec import PDFRequest
from ..reconcile import ReconcileRequest, reconcile
from ..related import RelatedRequest, harvest_related
from ..spreadsheet import SpreadsheetRequest, extract_spreadsheets


def _spec_parser(commands, name, help_text):
    sub = commands.add_parser(name, help=help_text)
    sub.add_argument("--spec", type=Path, required=True)
    sub.add_argument("--out", type=Path, required=True)
    return sub


def add_commands(commands):
    for name, help_text in (
        ("harvest-export", "Resume a background read-export job and acquire its result files"),
        ("prepare-acquisition", "Save a reusable acquisition spec preserving inherited scope"),
        ("acquire-site", "Resume discovery, API/file acquisition and document/record link feedback"),
        ("crawl-resources", "Resume discovery across pages, document links, related records and APIs"),
        ("harvest-related", "Resume and verify a graph of declared ArcGIS related records"),
        ("extract-documents", "Resume PDF pages, OCR, table geometry, forms, links and embedded binaries"),
        ("extract-json", "Resume faithful JSON documents and declared arrays"),
        ("extract-jsonlines", "Resume faithful JSONL records and observed file references"),
        ("extract-archives", "Resume verified ZIP and opt-in gzip/TAR derived files"),
        ("extract-spreadsheets", "Resume faithful sparse spreadsheet cells and metadata"),
        ("extract-delimited", "Resume faithful CSV/TSV records from verified acquired files"),
        ("extract-parquet", "Extract acquired Parquet rows and embedded binaries with resumable checkpoints"),
        ("harvest-hub", "Pin a Hub repository revision, acquire selected files and verify source hashes"),
    ):
        _spec_parser(commands, name, help_text)


def add_collection_jobs(commands):
    _spec_parser(commands, "harvest-attachments", "Discover and download ArcGIS record attachments")
    sub = _spec_parser(
        commands, "harvest-adaptive", "Choose Tableau partitions, verify contexts and collect their rows"
    )
    for name in (
        "max_probes_per_run",
        "max_nodes",
        "max_partitions_per_run",
        "max_requests",
        "max_total_bytes",
        "max_records",
        "max_output_bytes",
        "max_difference_bytes",
    ):
        sub.add_argument("--" + name.replace("_", "-"), type=int)
    sub.add_argument("--max-seconds", type=float)

    sub = _spec_parser(
        commands,
        "reconcile",
        "Compare dataset occurrences and identities with durable input-bound checkpoints",
    )
    for name in (
        "max_rows_per_run",
        "max_input_bytes",
        "max_projected_bytes",
        "max_output_bytes",
        "max_record_bytes",
    ):
        sub.add_argument("--" + name.replace("_", "-"), type=int)
    for name in ("max_index_seconds", "max_validation_seconds"):
        sub.add_argument("--" + name.replace("_", "-"), type=float)


def run(command, args, output):
    acquisitions = {
        "harvest-export": (ExportRequest, harvest_export, "accepted"),
        "acquire-site": (AcquisitionRequest, acquire_site, "pipeline_exhausted"),
        "crawl-resources": (FrontierRequest, crawl_resources, "frontier_exhausted"),
    }
    if command == "prepare-acquisition":
        spec = read_json(args["spec"], 2_000_000)[0]
        request = AcquisitionRequest(**spec)
        atomic_write(output, json.dumps(request.runnable_spec(), indent=2))
        print(json.dumps({"spec": str(output), "network_requests": 0}))
        raise SystemExit(0)
    if command in acquisitions:
        spec = read_json(args["spec"], 2_000_000)[0]
        model, operation, success_key = acquisitions[command]
        result = asyncio.run(operation(model(**spec), output))
        print(json.dumps(result, indent=2))
        raise SystemExit(0 if result[success_key] else 2)

    spec = read_json(args.pop("spec"), 200_000)[0]
    if command in ("harvest-adaptive", "reconcile"):
        spec.update({k: v for k, v in args.items() if v is not None})
        if command == "reconcile":
            result = reconcile(ReconcileRequest.model_validate(spec), output)
        else:
            result = asyncio.run(harvest_adaptive(AdaptiveRequest.model_validate(spec), output))
    else:
        result = _run_spec(command, spec, output)
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result.get("accepted") else 2)


def _run_spec(command, spec, output):
    harvesters = {
        "harvest-related": (RelatedRequest, harvest_related),
        "harvest-hub": (HubRequest, harvest_hub),
        "harvest-attachments": (AttachmentRequest, harvest_attachments),
    }
    if command in harvesters:
        model, operation = harvesters[command]
        return asyncio.run(operation(model(**spec), output))

    extractors = {
        "extract-documents": (PDFRequest, extract_documents),
        "extract-json": (JSONDocumentRequest, extract_jsondocuments),
        "extract-jsonlines": (JSONLinesRequest, extract_jsonlines),
        "extract-archives": (ArchiveRequest, extract_archives),
        "extract-spreadsheets": (SpreadsheetRequest, extract_spreadsheets),
        "extract-delimited": (DelimitedRequest, extract_delimited),
        "extract-parquet": (ParquetRequest, extract_parquet),
    }
    model, extract = extractors[command]
    return extract(model(**spec), output)
