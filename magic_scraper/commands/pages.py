"""Scrape pages and read saved runs."""

import argparse
import asyncio
import json
from pathlib import Path
import re
from urllib.parse import urlsplit


def _nonblank(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("expected a nonempty value")
    return value


def _path(value: str) -> Path:
    try:
        return Path(_nonblank(value)).expanduser()
    except RuntimeError as exc:
        raise argparse.ArgumentTypeError("cannot expand home directory") from exc


def add_commands(commands):
    sub = commands.add_parser(
        "scrape", help="Extract records from a URL and save a local run", argument_default=argparse.SUPPRESS
    )
    sub.add_argument("url")
    sub.add_argument(
        "--render",
        choices=("off", "auto", "always"),
        default="auto",
        help="Use HTTP only, render when needed (default), or start in Chromium",
    )
    sub.add_argument(
        "--save-failure", action="store_true", help="Save acquisition diagnostics without the page body"
    )
    sub.add_argument("--timeout", type=float, default=10, help="Seconds per request (0.1–60)")
    sub.add_argument(
        "--allow-host",
        dest="allowed_hosts",
        action="append",
        help="Additional exact host for redirects or resources. Repeat for multiple hosts.",
    )
    sub.add_argument(
        "--revalidate", action="store_true", help="Conditionally refresh public GETs with --render off"
    )
    sub.add_argument(
        "--capture-replay", action="store_true", help="Save a private snapshot for one public HTML page"
    )
    sub.add_argument(
        "--listing-candidate",
        dest="listing_candidates",
        action="append",
        help="Rank a same-origin HTTPS listing URL if the listing is missing. Repeat up to 100 times.",
    )
    sub.add_argument(
        "--expected-gtin", type=_nonblank, help="Check an exact product GTIN before releasing records"
    )
    sub.add_argument(
        "--replacement-url",
        type=_nonblank,
        help="Verify a same-origin replacement for one page with --want sku --want price and automatic selection",
    )
    sub.add_argument(
        "--replacement-sku", type=_nonblank, help="Require the exact seller SKU on the replacement"
    )
    sub.add_argument("--max-pages", type=int, default=1, help="Pagination limit (1–20, default 1)")
    sub.add_argument(
        "--want", action="append", metavar="FIELD", help="Request a field or JSON Pointer, repeatable"
    )
    sub.add_argument("--row", type=_nonblank, help="CSS row selector")
    sub.add_argument("--field", action="append", default=[], metavar="NAME=CSS", help="CSS field, repeatable")
    sub.add_argument("--next-selector", type=_nonblank, help="CSS selector for the next page link")
    sub.add_argument(
        "--fast-css", action="store_true", help="Skip auxiliary sections for supported static CSS"
    )
    sub.add_argument("--key-field", type=_nonblank, help="Check record identities for duplicates")
    sub.add_argument(
        "--required",
        action="append",
        dest="required_fields",
        metavar="FIELD",
        help="Report missing values for this field, repeatable",
    )
    sub.add_argument(
        "--strict",
        action="store_true",
        help="Hold incomplete or uncertain batches for review and skip export",
    )
    sub.add_argument("--field-path", action="append", default=[], metavar="NAME=/PATH")
    sub.add_argument("--nullable", action="append", dest="nullable_fields", metavar="FIELD")
    sub.add_argument("--expected-total", type=int, help="Check the observed count against a known total")
    sub.add_argument("--since-run", type=_nonblank, help="Compare against a saved run ID using --key-field")
    sub.add_argument(
        "--out", type=_path, help="Parent directory for each timestamped JSON and CSV export folder"
    )

    sub = commands.add_parser("rank-listings", help="Rank proposed listing URLs locally without any requests")
    sub.add_argument("original")
    sub.add_argument("candidates", nargs="+")
    sub.add_argument("--limit", type=int, default=5, choices=range(1, 21))

    sub = commands.add_parser(
        "read", help="Read a saved run or page through a section offline", argument_default=argparse.SUPPRESS
    )
    sub.add_argument("run_id")
    sub.add_argument("--offset", type=int, help="Skip this many sections or rows (default 0)")
    sub.add_argument("--limit", type=int, help="Maximum sections or rows (1–100, default 25)")
    sub.add_argument("--char-offset", type=int, help="Continue a JSON fragment in the selected --section")
    sub.add_argument("--verify-full", action="store_true", help="Rehash the entire selected --section")
    mode = sub.add_mutually_exclusive_group()
    mode.add_argument("--section", type=_nonblank, help="Read rows instead of listing sections")
    mode.add_argument("--review-task", action="store_true", help="Return a blind product identity task")
    mode.add_argument(
        "--product-reference", type=_path, help="Compare an independent offer JSON file to the saved snapshot"
    )
    mode.add_argument(
        "--product-references",
        type=_path,
        help="Review a captured batch against a JSON array of 1–25 independent offers",
    )
    mode.add_argument(
        "--replay", action="store_true", help="Compare offline re-extraction with the saved run"
    )


def _checked_url(value: str, label: str, base: str = "") -> str:
    from httpx import InvalidURL, URL
    from ..urls import normalize_url

    try:
        parts = urlsplit(value.strip())
        if parts.port == 0 or parts.netloc.endswith(":") or re.search(r"[\s\\*]", parts.netloc):
            raise ValueError("Invalid host or port")
        normalized = normalize_url(value, base)
        URL(normalized)  # The HTTP client also rejects malformed IP literals and DEL.
    except (InvalidURL, ValueError) as exc:
        raise ValueError(f"Invalid {label}. Check the host and port.") from exc
    return normalized


def _validate_scrape(args):
    from ..urls import origin

    url = _checked_url(args["url"], "URL")
    for host in args.get("allowed_hosts", ()):
        if host != host.strip():
            raise ValueError("--allow-host must be an exact hostname with an optional port")
        _checked_url(f"https://{host}", "--allow-host")

    want = [name.strip() for name in args.get("want", ())]
    if len(want) != len(set(want)):
        raise ValueError("Each --want must name a distinct field")
    if any(name.startswith("/") and re.search(r"~(?![01])", name) for name in want):
        raise ValueError("Use ~0 for ~ and ~1 for / in --want JSON Pointers")

    if candidates := args.get("listing_candidates"):
        from ..listing_candidates import _listing

        if len(candidates) > 100:
            raise ValueError("Supply at most 100 --listing-candidate URLs")
        source = _listing(args["url"])
        if not source or any(not _listing(candidate, source) for candidate in candidates):
            raise ValueError("Use --listing-candidate with same-origin HTTPS listing paths")

    if replacement := args.get("replacement_url"):
        target = _checked_url(replacement, "--replacement-url", url)
        if len(replacement) > 8000 or origin(target) != origin(url):
            raise ValueError("--replacement-url must be a same-origin URL of at most 8000 characters")
        if (
            not {"sku", "price"}.issubset(want)
            or args["max_pages"] != 1
            or args.get("row")
            or args["field"]
            or args["field_path"]
        ):
            raise ValueError(
                "--replacement-url requires --want sku --want price, one page and automatic field selection"
            )

    if since := args.get("since_run"):
        from ..keychain_results import load_index, run_path

        if not args.get("key_field"):
            raise ValueError("--since-run requires --key-field")
        load_index(run_path(since))


def run_scrape(args, output):
    from ..keychain import scrape

    _validate_scrape(args)
    paths = {}
    for pair in args.pop("field_path"):
        key, sep, path = pair.partition("=")
        key = key.strip()
        if not key or not sep or not path.startswith("/") or key in paths:
            raise ValueError("Each --field-path must be a unique NAME=/PATH pair")
        paths[key] = path
    args["field_paths"] = paths or None
    fields = {}
    for pair in args.pop("field"):
        key, sep, selector = pair.partition("=")
        key = key.strip()
        if not key or not sep or not selector.strip() or key in fields:
            raise ValueError("Each --field must be a unique NAME=CSS pair")
        fields[key] = selector.strip()
    result = asyncio.run(
        scrape(**args, fields=fields or None, output_dir=str(output.absolute()) if output else "")
    )
    print(json.dumps(result, indent=2, allow_nan=False))
    raise SystemExit(0 if result["status"] == "ok" else 2)


def _unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate key in product reference JSON")
    return obj


def _read_reference(path: Path, *, batch: bool):
    from pydantic import TypeAdapter
    from ..offer_review import OfferReference

    limit_kib = 400 if batch else 16
    if not path.is_file():
        raise ValueError(f"Expected a product reference file at {path}")
    with path.open("rb") as stream:
        data = stream.read(limit_kib * 1024 + 1)
    if len(data) > limit_kib * 1024:
        raise ValueError(f"Product reference file exceeds {limit_kib} KiB")
    expected = (
        "Expected a JSON array of 1–25 product reference objects"
        if batch
        else "Expected a JSON object for the product reference"
    )
    try:
        payload = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_keys)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(expected) from exc
    items = payload if batch else [payload]
    if not isinstance(items, list) or not 1 <= len(items) <= 25:
        raise ValueError(expected)
    for item in items:
        if not isinstance(item, dict) or any(isinstance(v, (list, dict)) for v in item.values()):
            raise ValueError(expected)
        if not item.keys() <= OfferReference.model_fields.keys():
            raise ValueError("Unexpected field in product reference JSON")
    if batch:
        return TypeAdapter(list[OfferReference]).validate_python(items)
    return OfferReference.model_validate(payload)


def run_read(args):
    from ..keychain import read_result

    if "section" not in args and ("verify_full" in args or "char_offset" in args):
        raise ValueError("--verify-full and --char-offset require --section")
    if ("offset" in args or "limit" in args) and any(
        key in args for key in ("review_task", "replay", "product_reference", "product_references")
    ):
        raise ValueError("--offset and --limit only apply to section lists and rows")
    for key in ("product_reference", "product_references"):
        if key in args:
            args[key] = _read_reference(args[key], batch=key == "product_references")
    try:
        result = asyncio.run(read_result(**args))
    except (KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise ValueError("Cannot read saved run. Check its index and section data.") from exc
    print(json.dumps(result, indent=2, allow_nan=False))
    if args.get("product_reference") is not None or args.get("product_references") is not None:
        raise SystemExit(0 if result["status"] in ("match", "withheld") else 2)
    if args.get("replay"):
        raise SystemExit(0 if result["status"] == "unchanged" else 2)
    raise SystemExit(2 if result.get("status") == "unknown_section" else 0)


def run_rank(args):
    from ..listing_candidates import rank_candidates

    if len(args["candidates"]) > 100:
        raise ValueError("Supply at most 100 candidate URLs")
    print(json.dumps({"suggestions": rank_candidates(**args), "requests": 0}, indent=2))
