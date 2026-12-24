"""Access discovery and local browser profiles."""

import asyncio
import json
from pathlib import Path

from ..access_paths import discover_access
from ..access_spec import AccessDiscoveryRequest
from ..batch_spec import read_json
from ..sessions import PrepareSessionRequest, ProfileLease, prepare_session
from .common import access_arguments, network_arguments, print_complete, read_small_json


def add_discover_access(commands):
    sub = commands.add_parser(
        "discover-access", help="Discover field access paths and verify them in fresh contexts"
    )
    sub.add_argument("url", nargs="?")
    sub.add_argument("--spec", type=Path)
    sub.add_argument("--out", type=Path, required=True)
    sub.add_argument("--browser", choices=["auto", "obscura", "chromium"], default=None)
    sub.add_argument("--max-seconds", type=float, default=None)
    sub.add_argument("--no-verify", action="store_true")


def add_sessions(commands):
    sub = commands.add_parser("prepare-session", help="Prepare or repair a private browser access profile")
    access_arguments(sub, required=True)
    sub.add_argument("url")
    sub.add_argument("--credential-policy", choices=["scoped", "legacy_origin"], default="scoped")
    sub.add_argument("--probes", type=Path, help="JSON list of HTTP or Tableau reader probes")
    sub.add_argument("--requests-dir", help="Private POST templates for read probes")
    sub.add_argument(
        "--ready-selector", required=True, help="Visible element that indicates the intended ready page"
    )
    sub.add_argument("--browser", choices=["auto", "obscura", "chromium"], default="auto")
    sub.add_argument(
        "--headed", action="store_true", help="Use a visible Chromium window for user interaction"
    )
    sub.add_argument("--actions", type=Path, help="Noncredential bootstrap actions JSON")
    sub.add_argument("--max-seconds", type=float, default=60)
    sub.add_argument("--lifetime-seconds", type=int, default=43200)
    sub.add_argument("--max-requests", type=int, default=100)
    sub.add_argument("--timeout", type=float, default=10)
    sub.add_argument("--delay", type=float, default=0.1)
    network_arguments(sub)

    sub = commands.add_parser(
        "inspect-session", help="Read only profile counts, grants, expiry and access status"
    )
    sub.add_argument("profile")
    sub.add_argument("--profiles-dir")


def run_discover_access(args, output):
    spec = read_json(args["spec"], 200_000)[0] if args["spec"] else {}
    for key in ("url", "browser", "max_seconds"):
        if args[key] is not None:
            spec[key] = args[key]
    if args["no_verify"]:
        spec["verify_fresh"] = False
    result = asyncio.run(discover_access(AccessDiscoveryRequest.model_validate(spec), output))
    print_complete(result)


def run_prepare(args):
    probes = args.pop("probes")
    if probes:
        args["probes"] = read_json(probes, 200_000)[0]
    actions = args.pop("actions")
    if actions:
        args["actions"] = read_small_json(actions, "Actions")
    result = asyncio.run(prepare_session(PrepareSessionRequest.model_validate(args)))
    print(json.dumps(result, indent=2))


def run_inspect(args):
    profile = ProfileLease(args["profile"], args["profiles_dir"], allow_expired=True)
    try:
        print(json.dumps(profile.metadata(), indent=2))
    finally:
        profile.close()
