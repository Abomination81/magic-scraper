"""Bounded, declared session renewal around the existing page-atomic collector."""

import json
import time
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from .access import REPAIR
from .artifacts import atomic_write
from .credentials import fingerprint, request_context
from .recipes import resolved_body
from .sessions import prepare_session


def matches_probe(recipe, repair, requests_dir=None):
    from .tableau_spec import TableauQuery, is_view

    native = recipe.adapter == "tableau" or recipe.adapter == "auto" and is_view(recipe.url)
    context = request_context(
        recipe.url, recipe.method, resolved_body(recipe, requests_dir), recipe.body_encoding
    )
    return any(
        request_context(p.url, p.method, p.body(repair.requests_dir), p.encoding(repair.requests_dir))
        == context
        and (
            not native
            or p.response_kind == "tableau"
            and (p.tableau or TableauQuery()) == (recipe.tableau or TableauQuery())
        )
        for p in repair.probes
    )


def validate_repair(request):
    from .tableau_spec import is_view

    recipe, repair = request.recipe, request.session_repair
    if recipe.adapter not in {"auto", "generic", "arcgis", "socrata", "tableau"}:
        raise ValueError("Unsupported collector for automatic session repair")
    if not request.access_profile or repair.credential_policy != "scoped" or not repair.probes:
        raise ValueError("Automatic repair requires a shared profile, scoped credentials and read probes")
    for key in ("access_profile", "profiles_dir", "allow_private", "respect_robots"):
        if getattr(request, key) != getattr(repair, key):
            raise ValueError("Session repair must use the collection's profile and scope")
    if {urlsplit(recipe.url).netloc, *request.allowed_hosts} != {
        urlsplit(repair.url).netloc,
        *repair.allowed_hosts,
    }:
        raise ValueError("Session repair must use the collection's host scope")
    if recipe.adapter == "tableau" or (recipe.adapter == "auto" and is_view(recipe.url)):
        from .tableau_spec import TableauQuery

        query = recipe.tableau or TableauQuery()
        if not any(
            p.response_kind == "tableau"
            and request_context(p.url) == request_context(recipe.url)
            and (p.tableau or TableauQuery()) == query
            for p in repair.probes
        ):
            raise ValueError(
                "Tableau repair needs a reader probe matching the selected view and data selection"
            )
    if not matches_probe(recipe, repair, request.requests_dir):
        raise ValueError("Session repair needs a probe matching the selected collection request")


async def harvest_with_repair(request, directory, *, client=None, initial_access=None, collect_once=None):
    from .harvest import harvest_once

    collect_once = collect_once or harvest_once

    validate_repair(request)
    started = time.monotonic()
    directory = Path(directory).expanduser().absolute()
    receipts = []
    receipt_path = directory / "session-repair.json"
    from .batch import no_symlink

    no_symlink(receipt_path)
    history = []
    if receipt_path.exists():
        if receipt_path.stat().st_size > 1_000_000:
            raise ValueError("Session repair history exceeds size limit")
        history = json.loads(receipt_path.read_text())["attempts"]
        if not isinstance(history, list) or len(history) > 20:
            raise ValueError("Invalid session repair history")

    def save_history():
        if (directory / "job.sqlite3").exists() and receipts:
            atomic_write(receipt_path, json.dumps({"attempts": (history + receipts)[-20:]}, indent=2))

    used_requests = used_bytes = used_pages = 0
    native_phases = Counter()
    result = None
    for attempt in range(request.max_session_repairs + 1):
        seconds = request.max_seconds - (time.monotonic() - started)
        if (
            seconds < 0.1
            or used_requests >= request.max_requests
            or used_bytes >= request.max_total_bytes
            or used_pages >= request.max_pages
        ):
            break
        execution = request.model_copy(
            update=dict(
                session_repair=None,
                max_requests=request.max_requests - used_requests,
                max_total_bytes=request.max_total_bytes - used_bytes,
                max_pages=request.max_pages - used_pages,
                max_seconds=seconds,
            )
        )
        try:
            result = await collect_once(execution, directory, client=client, initial_access=initial_access)
            used_requests += result["metrics"]["requests"]
            used_bytes += result["metrics"]["response_bytes"]
            used_pages += result["pages_this_run"]
            native_phases.update(result["metrics"].get("native_access", {}).get("phase_requests", {}))
            needs_repair = result["reason"] in {"fetch:" + kind for kind in REPAIR}
        except ValueError as exc:
            if str(exc) != "Access profile expired; prepare it again":
                consumed = getattr(exc, "session_metrics", {})
                exc.session_metrics = {
                    "requests": used_requests + consumed.get("requests", 0),
                    "response_bytes": used_bytes + consumed.get("response_bytes", 0),
                }
                raise
            needs_repair = True
        except Exception as exc:
            consumed = getattr(exc, "session_metrics", {})
            exc.session_metrics = {
                "requests": used_requests + consumed.get("requests", 0),
                "response_bytes": used_bytes + consumed.get("response_bytes", 0),
            }
            raise
        if not needs_repair or attempt == request.max_session_repairs:
            break
        repair = request.session_repair
        seconds = min(repair.max_seconds, request.max_seconds - (time.monotonic() - started))
        remaining = request.max_requests - used_requests
        byte_limit = request.max_total_bytes - used_bytes
        if seconds < 1 or remaining < 1 or byte_limit < 1024:
            break
        candidate = repair.model_copy(
            update=dict(
                max_seconds=seconds,
                max_requests=min(repair.max_requests, remaining),
                max_total_bytes=min(repair.max_total_bytes, byte_limit),
            )
        )
        receipt = {
            "attempt": attempt + 1,
            "contract_hash": fingerprint(repair.model_dump()),
            "at": time.time(),
            "status": "started",
        }
        receipts.append(receipt)
        # No new files before the collector creates its initial checkpoint.
        save_history()
        try:
            prepared = await prepare_session(candidate)
        except ValueError as exc:
            # Errors contain types/classifications, never credential or response values.
            metrics = getattr(exc, "session_metrics", {"requests": 0, "response_bytes": 0})
            used_requests += metrics["requests"]
            used_bytes += metrics["response_bytes"]
            receipt.update(status="failed", reason=str(exc), **metrics)
            if result is None:
                exc.session_metrics = {"requests": used_requests, "response_bytes": used_bytes}
                raise
            break
        receipt.update(
            status="verified",
            identity=prepared["identity"],
            revision=prepared["revision"],
            requests=prepared["requests"],
            response_bytes=prepared["response_bytes"],
            probes=prepared["probes"],
        )
        used_requests += prepared["requests"]
        used_bytes += prepared["response_bytes"]
        save_history()
        # Saved verified operation gates are authoritative after repair.
        initial_access = None
    if result is None:
        raise ValueError("Session repair exhausted its budget before collection could resume")
    result["session_repairs"] = receipts
    result["metrics"]["requests"] = used_requests
    result["metrics"]["response_bytes"] = used_bytes
    if "native_access" in result["metrics"]:
        result["metrics"]["native_access"]["phase_requests"] = dict(native_phases)
    result["pages_this_run"] = used_pages
    result["elapsed_seconds"] = round(time.monotonic() - started, 3)
    save_history()
    atomic_write(directory / "job.json", json.dumps(result, indent=2))
    return result
