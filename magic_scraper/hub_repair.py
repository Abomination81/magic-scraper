"""Verified source-session renewal around a pinned Hub inventory and file queue."""

import json
import time
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from .access import REPAIR
from .artifacts import atomic_write
from .batch import no_symlink
from .credentials import fingerprint, request_context
from .hub_access import revision_url
from .sessions import prepare_session
from .urls import origin


def validate_repair(request):
    repair = request.session_repair
    if not request.access_profile or repair.credential_policy != "scoped":
        raise ValueError("Hub repair requires a shared scoped profile")
    for key in ("access_profile", "profiles_dir", "allow_private", "respect_robots"):
        if getattr(request, key) != getattr(repair, key):
            raise ValueError("Hub repair must use the collection's profile and scope")
    if {urlsplit(request.hub_url).netloc, *request.allowed_hosts} != {
        urlsplit(repair.url).netloc,
        *repair.allowed_hosts,
    }:
        raise ValueError("Hub repair must use the collection's host scope")
    source = request_context(revision_url(request))
    if not any(
        request_context(p.url, p.method, p.body(repair.requests_dir)) == source for p in repair.probes
    ):
        raise ValueError("Hub repair needs a probe matching the revision-resolution read")


def needs_repair(result, request):
    if result.get("local_replay"):
        return False
    if result["reason"] in {"fetch:" + kind for kind in REPAIR}:
        return True
    binding = result.get("native_access", {}).get("source_binding")
    state = result.get("access", {}).get("origin_states", {}).get(origin(request.hub_url), {})
    return bool(binding and state.get("operations", {}).get(binding, {}).get("kind") in REPAIR)


async def harvest_with_repair(request, output, *, client=None, initial_access=None):
    from .hub import HubJob

    validate_repair(request)
    output = Path(output).expanduser().absolute()
    history_path = output / "hub-session-repair.json"
    no_symlink(history_path)
    history = []
    if history_path.exists():
        if history_path.stat().st_size > 1_000_000:
            raise ValueError("Hub repair history exceeds size limit")
        history = json.loads(history_path.read_text())["attempts"]
        if not isinstance(history, list) or len(history) > 20:
            raise ValueError("Invalid Hub repair history")
    receipts, result = [], None
    started = time.monotonic()
    used_requests = used_bytes = used_pages = used_files = 0
    phases = Counter()

    def save():
        if receipts and (output / "hub.sqlite3").exists():
            atomic_write(history_path, json.dumps({"attempts": (history + receipts)[-20:]}, indent=2))

    for attempt in range(request.max_session_repairs + 1):
        seconds = request.max_seconds - (time.monotonic() - started)
        if (
            seconds < 0.1
            or used_requests >= request.max_requests
            or used_bytes >= request.max_total_bytes
            or used_pages >= request.max_pages_per_run
            or used_files >= request.max_files_per_run
        ):
            break
        execution = request.model_copy(
            update=dict(
                session_repair=None,
                max_seconds=seconds,
                max_requests=request.max_requests - used_requests,
                max_total_bytes=request.max_total_bytes - used_bytes,
                max_pages_per_run=request.max_pages_per_run - used_pages,
                max_files_per_run=request.max_files_per_run - used_files,
                retry_failed=request.retry_failed or attempt > 0,
            )
        )
        try:
            result = await HubJob(
                execution, output, client=client, initial_access=initial_access if attempt == 0 else None
            ).run()
            if result.get("status") == "busy":
                return result
            used_requests += result["requests_this_run"]
            used_bytes += result["response_bytes_this_run"]
            used_pages += result["pages_this_run"]
            used_files += result.get("batch", {}).get("files_attempted_this_run", 0)
            phases.update(result.get("native_access", {}).get("phase_requests", {}))
            repair_needed = needs_repair(result, request)
        except (ValueError, OSError) as exc:
            if str(exc) != "Access profile expired; prepare it again":
                child = getattr(exc, "session_metrics", {})
                exc.session_metrics = {
                    "requests": used_requests + child.get("requests", 0),
                    "response_bytes": used_bytes + child.get("response_bytes", 0),
                }
                raise
            repair_needed = True
        if not repair_needed or attempt == request.max_session_repairs:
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
        receipt = dict(
            attempt=attempt + 1,
            at=time.time(),
            contract_hash=fingerprint(repair.model_dump()),
            status="started",
        )
        receipts.append(receipt)
        save()
        try:
            prepared = await prepare_session(candidate)
        except ValueError as exc:
            metrics = getattr(exc, "session_metrics", {"requests": 0, "response_bytes": 0})
            used_requests += metrics["requests"]
            used_bytes += metrics["response_bytes"]
            receipt.update(status="failed", reason=str(exc), **metrics)
            if result is None:
                save()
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
        save()
    if result is None:
        raise ValueError("Hub repair exhausted its budget before collection could resume")
    result.update(
        session_repairs=receipts,
        requests_this_run=used_requests,
        response_bytes_this_run=used_bytes,
        pages_this_run=used_pages,
        files_attempted_this_run=used_files,
        elapsed_seconds=round(time.monotonic() - started, 3),
    )
    if "native_access" in result:
        result["native_access"]["phase_requests"] = dict(phases)
    save()
    atomic_write(output / "report.json", json.dumps(result, indent=2))
    return result
