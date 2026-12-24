"""Tableau inspection, coverage and partitioned collections."""

import asyncio
import json
from pathlib import Path

from ..artifacts import atomic_write
from ..batch import harvest_batch
from ..batch_spec import BatchOptions, BatchRequest, TableauBatchRequest, compile_tableau_batch, read_json
from ..tableau_inspect import TableauInspectRequest, inspect_tableau
from ..tableau_walk import TableauWalkRequest, walk_tableau
from .common import access_arguments, model_limits, network_arguments, print_complete


def add_commands(commands):
    sub = commands.add_parser(
        "audit-tableau", help="Audit saved Tableau fields, selections and coverage locally"
    )
    sub.add_argument("--inventory", type=Path, required=True)
    sub.add_argument("--field-profile", type=Path)
    sub.add_argument("--collection-report", type=Path)
    sub.add_argument("--required-field", action="append", default=[])
    sub.add_argument("--max-input-bytes", type=int, default=64 * 1024 * 1024)
    sub.add_argument("--out", type=Path, required=True)

    sub = commands.add_parser("inspect-tableau", help="Map Tableau sheets, tables, filters and parameters")
    sub.add_argument("url")
    sub.add_argument("--out", type=Path, required=True)
    access_arguments(sub)
    sub.add_argument("--browser", choices=["auto", "obscura", "chromium"], default="auto")
    network_arguments(sub)
    model_limits(
        sub,
        TableauInspectRequest,
        integers=("max_requests", "max_sheets", "max_domain_values", "max_total_bytes", "max_response_bytes"),
        floats=("timeout", "delay", "max_seconds"),
    )

    sub = commands.add_parser(
        "plan-tableau", help="Compile inspected filter/parameter domains into a bounded batch"
    )
    sub.add_argument("--inventory", required=True, dest="inventory_file")
    sub.add_argument("--recipe", type=Path, required=True)
    sub.add_argument(
        "--axes",
        type=Path,
        required=True,
        help="JSON array of parameter/filter axes and optional native-value subsets",
    )
    sub.add_argument("--max-partitions", type=int, default=1000)
    _partition_arguments(sub)

    sub = commands.add_parser(
        "harvest-batch", help="Resume selected collection jobs and report cross-partition overlaps"
    )
    sub.add_argument("manifest", type=Path)
    sub.add_argument("--collection-options", type=Path, help="JSON object of per-child HarvestOptions")
    sub.add_argument("--out", type=Path, required=True)
    model_limits(
        sub,
        BatchOptions,
        integers=(
            "max_partitions_per_run",
            "max_requests",
            "max_total_bytes",
            "max_records",
            "max_output_bytes",
        ),
        floats=("max_seconds",),
    )

    sub = commands.add_parser(
        "walk-tableau", help="Discover and recheck dependent filter/parameter paths with durable resume"
    )
    sub.add_argument("--recipe", type=Path, required=True)
    sub.add_argument("--axes", type=Path, required=True)
    sub.add_argument("--collection-options", type=Path)
    _partition_arguments(sub)
    model_limits(
        sub,
        TableauWalkRequest,
        integers=(
            "max_nodes",
            "max_contexts_per_run",
            "max_domain_values",
            "max_requests",
            "max_total_bytes",
        ),
        floats=("max_seconds", "context_seconds"),
    )


def _partition_arguments(sub):
    sub.add_argument("--identity-path", action="append", default=[], dest="identity_paths")
    sub.add_argument("--comparison-path", action="append", default=[], dest="comparison_paths")
    sub.add_argument("--out", type=Path, required=True)


def audit(args, output):
    from ..tableau_coverage_files import run_audit

    result = run_audit(
        args["inventory"],
        output,
        field_profile_path=args["field_profile"],
        collection_report_path=args["collection_report"],
        required_fields=args["required_field"],
        max_input_bytes=args["max_input_bytes"],
    )
    print(json.dumps(result, indent=2))


def run_inspect(args, output):
    result = asyncio.run(inspect_tableau(TableauInspectRequest.model_validate(args), output))
    print_complete(result)


def run_batch(command, args, output):
    if command == "harvest-batch":
        args["manifest"] = read_json(args["manifest"])[0]
    else:
        args["recipe"] = read_json(args["recipe"], 200_000)[0]
        args["axes"] = read_json(args["axes"], 2_000_000)[0]
    if command == "plan-tableau":
        manifest = compile_tableau_batch(TableauBatchRequest.model_validate(args))
        return _save_plan(manifest, output)

    options = args.pop("collection_options")
    args["collection"] = read_json(options, 200_000)[0] if options else {}
    if command == "walk-tableau":
        result = asyncio.run(walk_tableau(TableauWalkRequest.model_validate(args), output))
    else:
        result = asyncio.run(harvest_batch(BatchRequest.model_validate(args), output))
    print_complete(result)


def _save_plan(manifest, output):
    atomic_write(output, manifest.model_dump_json(indent=2))
    print(
        json.dumps(
            {
                "status": "planned",
                "partitions": len(manifest.partitions),
                "manifest_file": str(output.absolute()),
                "coverage": "selected_observed_choices",
            }
        )
    )
