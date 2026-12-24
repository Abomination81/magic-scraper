"""Compile collection recipes and configure harvests."""

import asyncio
import json
from pathlib import Path

from ..artifacts import atomic_write
from ..batch_spec import read_json
from ..captures import ApiCapture, CaptureCompileRequest, compile_capture
from ..harvest import HarvestRequest, harvest
from ..models import ApiOperation
from ..recipes import CollectionRecipe, compile_operation
from .common import access_arguments, network_arguments, print_complete, read_small_json


def add_capture(commands):
    sub = commands.add_parser("compile-capture", help="Compile one exact captured POST/GraphQL request")
    sub.add_argument("captures", type=Path)
    sub.add_argument("--capture", required=True)
    sub.add_argument("--requests-dir")
    sub.add_argument("--read-post", action="store_true")
    sub.add_argument("--out", type=Path, required=True)


def add_commands(commands):
    sub = commands.add_parser("compile-api", help="Compile a discovered read API into a collection recipe")
    sub.add_argument("catalog", type=Path)
    sub.add_argument("--operation", required=True, help="Operation ID from api-catalog.json")
    sub.add_argument("--out", type=Path, required=True)
    sub.add_argument(
        "--read-post", action="store_true", help="Confirm a non-GraphQL POST operation only reads data"
    )
    sub.add_argument("--requests-dir")

    _add_harvest(commands)


def _add_harvest(commands):
    sub = commands.add_parser(
        "harvest", help="Collect a JSON API into a resumable SQLite job and full JSONL dataset"
    )
    access_arguments(sub)
    sub.add_argument("url", nargs="?")
    sub.add_argument("--requests-dir")
    sub.add_argument("--method", choices=["GET", "POST"], default=None)
    sub.add_argument("--adapter", choices=["auto", "generic", "arcgis", "socrata", "tableau"], default=None)
    sub.add_argument("--browser", choices=["auto", "obscura", "chromium"], default="auto")
    sub.add_argument("--arcgis-partition-size", type=int, default=10_000)
    sub.add_argument("--max-inventory-ids", type=int, default=10_000_000)
    sub.add_argument(
        "--session-repair", type=Path, help="JSON PrepareSessionRequest with matching read probes"
    )
    sub.add_argument("--max-session-repairs", type=int, default=1)
    sub.add_argument(
        "--json-body",
        type=Path,
        help="Local JSON request object; prefer captured references for private values",
    )
    sub.add_argument("--read-only", action="store_true", default=None)
    for field in ("page-body-path", "limit-body-path", "cursor-body-path"):
        sub.add_argument("--" + field, default=None)
    sub.add_argument("--recipe", type=Path)
    sub.add_argument("--out", type=Path, required=True, help="Job directory; repeat to resume")
    sub.add_argument(
        "--row-path", default=None, help="JSON Pointer to records; empty string selects root array"
    )
    sub.add_argument(
        "--key", action="append", default=None, dest="key_paths", help="JSON Pointer to stable record key"
    )
    sub.add_argument("--require", action="append", default=None, dest="required_fields")
    sub.add_argument(
        "--pagination", choices=["auto", "single", "next", "cursor", "offset", "page", "link"], default=None
    )
    for name in (
        "next-path",
        "total-path",
        "has-more-path",
        "snapshot-path",
        "page-param",
        "limit-param",
        "cursor-param",
    ):
        sub.add_argument("--" + name, default=None)
    sub.add_argument("--page-size", type=int, default=None)
    sub.add_argument("--start", type=int, default=None)
    sub.add_argument("--expected-count", type=int, default=None)
    network_arguments(sub)
    sub.add_argument("--max-pages", type=int, default=1000)
    sub.add_argument("--max-requests", type=int, default=3000)
    sub.add_argument("--max-records", type=int, default=1_000_000)
    sub.add_argument("--max-output-bytes", type=int, default=10 * 1024**3)
    sub.add_argument("--max-total-bytes", type=int, default=1024**3)
    sub.add_argument("--max-response-bytes", type=int, default=5_000_000)
    sub.add_argument("--max-seconds", type=float, default=300)
    sub.add_argument(
        "--max-validation-seconds",
        type=float,
        default=600,
        help="Time limit for verified local collection replay with an expired profile",
    )
    sub.add_argument("--timeout", type=float, default=15)
    sub.add_argument("--delay", type=float, default=0.1)
    sub.add_argument("--retry-failed", action="store_true")


def _select_capture(args):
    matches = []
    with args["captures"].open("rb") as stream:
        total = 0
        while raw := stream.readline(5_000_001):
            total += len(raw)
            if len(raw) > 5_000_000 or total > 100_000_000:
                raise ValueError("Capture input exceeds byte bounds")
            item = json.loads(raw)
            if item.get("id") == args["capture"]:
                matches.append(ApiCapture.model_validate(item))
    if len(matches) != 1:
        raise ValueError("Select exactly one capture ID")
    return matches[0]


def _select_operation(args):
    source = args["catalog"]
    if source.stat().st_size > 20_000_000:
        raise ValueError("API catalog exceeds 20 MB")
    operations = json.loads(source.read_text())
    if not isinstance(operations, list):
        raise ValueError("Expected an api-catalog.json array")
    matches = [op for op in operations if isinstance(op, dict) and op.get("id") == args["operation"]]
    if len(matches) != 1:
        raise ValueError("Select exactly one operation ID from the catalog")
    return matches[0]


def run_compile(command, args, output):
    if command == "compile-capture":
        recipe = compile_capture(
            CaptureCompileRequest(
                capture=_select_capture(args),
                requests_dir=args["requests_dir"],
                allow_read_post=args["read_post"],
            )
        )
    else:
        recipe = compile_operation(
            ApiOperation.model_validate(_select_operation(args)),
            allow_read_post=args["read_post"],
            requests_dir=args["requests_dir"],
        )
    atomic_write(output, recipe.model_dump_json(indent=2))
    message = {"status": "compiled", "recipe_file": str(output.absolute())}
    if command == "compile-api":
        message["validation"] = "Collection will validate the response and pagination at runtime"
    print(json.dumps(message))


def run_harvest(args, output):
    repair = args.pop("session_repair")
    if repair:
        args["session_repair"] = read_json(repair, 200_000)[0]
    if args.get("json_body"):
        args["json_body"] = read_small_json(args["json_body"], "Request body")
    recipe_file = args.pop("recipe")
    if recipe_file:
        recipe = read_small_json(recipe_file, "Recipe")
        if not isinstance(recipe, dict):
            raise ValueError("Recipe must be a JSON object")
    else:
        recipe = {}
    for key in list(args):
        if key in CollectionRecipe.model_fields:
            value = args.pop(key)
            if value is not None:
                recipe[key] = value
    request = HarvestRequest(recipe=CollectionRecipe.model_validate(recipe), **args)
    print_complete(asyncio.run(harvest(request, output)))
