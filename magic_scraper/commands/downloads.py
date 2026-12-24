"""Single downloads and manifest-based file batches."""

import asyncio
import json
from pathlib import Path

from ..batch_spec import read_json
from ..downloads import DownloadRequest, download
from ..file_batch import FileBatchOptions, download_batch, plan_downloads
from .common import access_arguments, network_arguments, print_complete


def add_batch_commands(commands):
    sub = commands.add_parser(
        "plan-downloads", help="Compile discovered download nodes into a JSONL file queue"
    )
    sub.add_argument("report", type=Path)
    sub.add_argument("--out", type=Path, required=True)

    sub = commands.add_parser(
        "download-batch", help="Resume a manifest of files and preserve all source associations"
    )
    sub.add_argument("manifest", type=Path)
    sub.add_argument("--options", type=Path)
    sub.add_argument("--out", type=Path, required=True)


def add_download(commands):
    sub = commands.add_parser("download", help="Stream a large file to disk with verified resume")
    access_arguments(sub)
    sub.add_argument("url")
    sub.add_argument(
        "--out", type=Path, required=True, help="Destination filename; partial state lives beside it"
    )
    network_arguments(sub)
    sub.add_argument("--allow-html", action="store_true")
    sub.add_argument("--timeout", type=float, default=30)
    sub.add_argument("--max-seconds", type=float, default=300)
    sub.add_argument("--max-requests", type=int, default=20)
    sub.add_argument("--max-validation-seconds", type=float, default=600)
    sub.add_argument("--max-bytes", type=int, default=10 * 1024**3)
    sub.add_argument("--transfer-budget", type=int, default=10 * 1024**3)
    sub.add_argument("--sha256", default="", dest="expected_sha256")
    sub.add_argument("--delay", type=float, default=0.1)
    sub.add_argument("--retries", type=int, default=3)


def run(command, args, output):
    if command == "plan-downloads":
        print(json.dumps(plan_downloads(args["report"], output), indent=2))
        raise SystemExit(0)
    if command == "download":
        print_complete(asyncio.run(download(DownloadRequest.model_validate(args), output)))

    opts = read_json(args["options"], 200_000)[0] if args["options"] else {}
    result = asyncio.run(download_batch(args["manifest"], output, FileBatchOptions(**opts)))
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result.get("accepted") else 2)
