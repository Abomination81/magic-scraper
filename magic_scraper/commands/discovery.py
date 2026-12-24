"""Discovery, API inventory, recovery and exploration."""

import asyncio
from pathlib import Path

from ..batch_spec import read_json
from ..explore import ExploreRequest
from ..models import DiscoveryRequest, RecoveryRequest
from ..service import execute
from .common import access_arguments, model_limits, read_small_json

COMMANDS = {
    "discover": "Map pages, files and APIs within a bounded crawl",
    "apis": "Build an API catalog from site discovery",
    "resolve": "Find candidate replacements for a moved URL",
    "explore": "Inspect interactions and requests in a browser",
}


def add_commands(commands):
    for name, description in COMMANDS.items():
        sub = commands.add_parser(name, help=description, description=description)
        sub.add_argument("--requests-dir", help="Private captured request-template directory")
        access_arguments(sub)
        sub.add_argument("url")
        sub.add_argument("--seed-url", "--catalog", action="append", default=[], dest="seed_urls")
        sub.add_argument("--allow-host", action="append", default=[], dest="allowed_hosts")
        sub.add_argument("--max-pages", type=int, default=30)
        sub.add_argument("--max-depth", type=int, default=3)
        sub.add_argument("--max-requests", type=int, default=100)
        sub.add_argument("--max-assets", type=int, default=30)
        sub.add_argument("--max-browser-pages", type=int, default=3)
        sub.add_argument("--timeout", type=float, default=10)
        sub.add_argument("--delay", type=float, default=0.1)
        sub.add_argument(
            "--browser",
            choices=["obscura", "chromium", "auto"]
            if name == "explore"
            else ["off", "obscura", "chromium", "auto"],
            default="auto" if name == "explore" else "off",
        )
        sub.add_argument("--actions", type=Path, help="JSON array of explicit browser actions")
        sub.add_argument(
            "--allow-private",
            action="store_true",
            help="Allow local/private target addresses for development",
        )
        sub.add_argument("--no-probe", action="store_true")
        sub.add_argument("--ignore-robots", action="store_true")
        sub.add_argument("--out", type=Path)
        sub.add_argument("--state-dir", type=Path)
        if name == "explore":
            _explore_arguments(sub)
        if name == "resolve":
            sub.add_argument("--title", default="")
            sub.add_argument("--publisher", default="")
            sub.add_argument("--require", action="append", default=[], dest="required_fields")
            sub.add_argument("--candidate-url", action="append", default=[], dest="candidate_urls")
            sub.add_argument("--no-search", action="store_true")
        else:
            sub.add_argument(
                "--har", type=Path, help="Import a local HAR; raw headers and bodies are not exported"
            )


def _explore_arguments(sub):
    sub.add_argument(
        "--visual-capture",
        type=Path,
        help="JSON bounded canvas screenshot and optional local OCR policy",
    )
    sub.add_argument(
        "--event-capture",
        type=Path,
        help="JSON bounded SSE/WebSocket capture policy and explicit socket read contracts",
    )
    sub.add_argument(
        "--session-repair",
        type=Path,
        help="JSON same-profile preparation with matching file probes for browser export renewal",
    )
    sub.add_argument(
        "--native-download-options",
        dest="native_downloads",
        type=Path,
        help="JSON native HTTP evidence/retry policy; requires --capture-browser-files",
    )
    sub.add_argument(
        "--capture-browser-files",
        action="store_true",
        help="Capture emitted files and enable popup target inventory",
    )
    sub.add_argument(
        "--discover-popups",
        action="store_true",
        help="Inventory and replay scoped popup/tab controls",
    )
    model_limits(
        sub,
        ExploreRequest,
        integers=(
            "max_targets",
            "max_session_repairs",
            "max_session_repair_attempts",
            "max_browser_files",
            "max_browser_file_bytes",
            "max_browser_active_downloads",
            "max_states",
            "max_actions",
            "max_branches",
            "max_branches_per_run",
            "max_network_events",
            "max_checkpoint_bytes",
            "max_checkpoint_record_bytes",
            "max_action_depth",
            "max_controls",
            "max_options",
            "max_frames",
            "max_scroll_steps",
            "max_dom_items",
            "max_text_chars",
            "settle_ms",
        ),
        floats=(
            "max_seconds",
            "settle_timeout",
            "max_validation_seconds",
            "max_target_wait_seconds",
            "max_browser_download_seconds",
            "max_browser_event_wait_seconds",
        ),
    )
    sub.add_argument("--form-values", type=Path, help="JSON object mapping selectors to candidate values")
    sub.add_argument("--click-selector", action="append", default=[], dest="click_selectors")
    sub.add_argument("--allow-read-post", action="append", default=[], dest="allowed_read_posts")
    sub.add_argument("--no-follow-links", action="store_true")
    sub.add_argument("--no-static", action="store_true")
    sub.add_argument(
        "--retry-failed",
        action="store_true",
        help="Retry failed UI paths while preserving cooldown deadlines",
    )


def run(command, args, output):
    state, har = args.pop("state_dir"), args.pop("har", None)
    actions = args.pop("actions")
    args["probe_apis"] = not args.pop("no_probe")
    if actions:
        args["actions"] = read_small_json(actions, "Actions")
    if command == "resolve":
        args["search"] = not args.pop("no_search")
        request = RecoveryRequest.model_validate(args)
    elif command == "explore":
        for key in ("visual_capture", "event_capture", "session_repair", "native_downloads"):
            if args.get(key) is not None:
                args[key] = read_json(args[key], 200_000)[0]
        form_values = args.pop("form_values")
        if form_values:
            args["form_values"] = read_small_json(form_values, "Form values")
        args["follow_links"] = not args.pop("no_follow_links")
        args["static_discovery"] = not args.pop("no_static")
        request = ExploreRequest.model_validate(args)
    else:
        request = DiscoveryRequest.model_validate(args)
    return asyncio.run(execute(request, output=output, state_dir=state, har=har))
