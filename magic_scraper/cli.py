"""Local CLI. No v2 config, sessions, or global MCP registration is changed."""

from __future__ import annotations

import argparse
import json

from pydantic import ValidationError

from . import __version__
from .commands import collection, discovery, downloads, jobs, pages, sessions, tableau
from .commands.common import access_arguments as access_arguments


def parser():
    p = argparse.ArgumentParser(
        prog="magic-scraper",
        description="Extract records, check coverage and resume web collections.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Try a page\n"
            "  magic-scraper scrape https://example.com --render off --field title=h1\n"
            "  magic-scraper read RUN_ID --section records\n\n"
            "Use magic-scraper COMMAND --help for options."
        ),
    )
    p.add_argument("--version", action="version", version=__version__)
    commands = p.add_subparsers(title="commands", metavar="COMMAND", dest="command", required=True)
    pages.add_commands(commands)
    discovery.add_commands(commands)
    sessions.add_discover_access(commands)
    collection.add_capture(commands)
    jobs.add_commands(commands)
    downloads.add_batch_commands(commands)
    jobs.add_collection_jobs(commands)
    tableau.add_commands(commands)
    downloads.add_download(commands)
    collection.add_commands(commands)
    sessions.add_sessions(commands)
    return p


def _dispatch(command, args, output):
    match command:
        case "scrape":
            return pages.run_scrape(args, output)
        case "rank-listings":
            return pages.run_rank(args)
        case "read":
            return pages.run_read(args)
        case "discover-access":
            return sessions.run_discover_access(args, output)
        case "inspect-session":
            return sessions.run_inspect(args)
        case "prepare-session":
            return sessions.run_prepare(args)
        case "compile-capture" | "compile-api":
            return collection.run_compile(command, args, output)
        case "harvest":
            return collection.run_harvest(args, output)
        case "audit-tableau":
            return tableau.audit(args, output)
        case "inspect-tableau":
            return tableau.run_inspect(args, output)
        case "plan-tableau" | "walk-tableau" | "harvest-batch":
            return tableau.run_batch(command, args, output)
        case "plan-downloads" | "download-batch" | "download":
            return downloads.run(command, args, output)
        case _:
            return jobs.run(command, args, output)


def main():
    p = parser()
    args = vars(p.parse_args())
    command = args.pop("command")
    output = args.pop("out", None)
    try:
        if "ignore_robots" in args:
            args["respect_robots"] = not args.pop("ignore_robots")
        if command not in discovery.COMMANDS:
            return _dispatch(command, args, output)
        result, report = discovery.run(command, args, output)
    except ValidationError as exc:
        messages = [
            f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors(include_input=False)
        ]
        p.exit(3, "Cannot run scraper: " + "; ".join(messages) + "\n")
    except (ValueError, OSError) as exc:
        p.exit(3, f"Cannot run scraper: {exc}\n")
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if report["status"] in ("complete", "recovered") else 2)
