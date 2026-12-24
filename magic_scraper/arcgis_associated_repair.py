"""Bounded, independently verified renewal for collected ArcGIS associated reads."""

import json
import time
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlsplit
from filelock import FileLock

from .access import REPAIR
from .arcgis_access import collected_source
from .artifacts import atomic_write
from .batch import no_symlink
from .credentials import fingerprint, request_context
from .file_batch import FileStore
from .related_source import open_arcgis_seeds
from .sessions import prepare_session
from .urls import origin


def source_descriptor(request):
    with ExitStack() as stack:
        if getattr(request, "source_kind", "collection") == "relations":
            from .attachment_graph import AttachmentGraph

            descriptor = AttachmentGraph(request, stack).native_source
        else:
            source, *_ = open_arcgis_seeds(request, stack)
            descriptor = collected_source(source, request)
        if descriptor is None:
            raise ValueError("Associated repair requires a collected scoped native source")
        return descriptor


def validate_repair(request, source):
    repair = request.session_repair
    if not request.access_profile or repair.credential_policy != "scoped":
        raise ValueError("Associated repair requires a shared scoped profile")
    for key in ("access_profile", "profiles_dir", "allow_private", "respect_robots"):
        if getattr(request, key) != getattr(repair, key):
            raise ValueError("Associated repair must use the source profile and scope")
    if {urlsplit(source.url).netloc, *request.allowed_hosts} != {
        urlsplit(repair.url).netloc,
        *repair.allowed_hosts,
    }:
        raise ValueError("Associated repair must use the source host scope")
    context = request_context(source.url, source.method, source.body, source.body_encoding)
    if not any(
        request_context(p.url, p.method, p.body(repair.requests_dir), p.encoding(repair.requests_dir))
        == context
        for p in repair.probes
    ):
        raise ValueError("Associated repair needs a probe matching the collected source operation")


async def harvest_with_repair(job_type, request, output, *, client=None, initial_access=None):
    source = source_descriptor(request)
    validate_repair(request, source)
    output = Path(output).expanduser().absolute()
    name = "attachments" if hasattr(request, "max_features_per_run") else "relations"
    history_path = output / "associated-session-repair.json"
    no_symlink(history_path)
    history = []
    if history_path.exists():
        if history_path.stat().st_size > 1_000_000:
            raise ValueError("Associated repair history exceeds size limit")
        history = json.loads(history_path.read_text())["attempts"]
        if not isinstance(history, list) or len(history) > 20:
            raise ValueError("Invalid associated repair history")
    receipts, result, phases = [], None, Counter()
    used_requests = used_bytes = used_ranges = 0
    counters = (
        {"max_features_per_run": "feature_lists_this_run", "max_files_per_run": "files_attempted_this_run"}
        if name == "attachments"
        else {"max_nodes_per_run": "nodes_expanded_this_run"}
    )
    used = dict.fromkeys(counters, 0)
    started = time.monotonic()

    def save():
        if receipts and (output / (name + ".sqlite3")).exists():
            atomic_write(history_path, json.dumps({"attempts": (history + receipts)[-20:]}, indent=2))

    try:
        for attempt in range(request.max_session_repairs + 1):
            seconds = request.max_seconds - (time.monotonic() - started)
            if (
                seconds < 0.1
                or used_requests >= request.max_requests
                or used_bytes >= request.max_total_bytes
                or any(used[k] >= getattr(request, k) for k in counters)
            ):
                break
            execution = request.model_copy(
                update=dict(
                    session_repair=None,
                    max_seconds=seconds,
                    max_requests=request.max_requests - used_requests,
                    max_total_bytes=request.max_total_bytes - used_bytes,
                    retry_failed=request.retry_failed or attempt > 0,
                    **{k: getattr(request, k) - used[k] for k in counters},
                )
            )
            try:
                result = await job_type(
                    execution, output, client=client, initial_access=initial_access if attempt == 0 else None
                ).run()
                if result.get("status") == "busy":
                    return result
                used_requests += result["requests_this_run"]
                used_bytes += result["response_bytes_this_run"]
                used_ranges += result.get("ranges_committed_this_run", 0)
                phases.update(result.get("native_access", {}).get("phase_requests", {}))
                for key, field in counters.items():
                    used[key] += result.get(field, result.get("batch", {}).get(field, 0))
                state = result.get("access", {}).get("origin_states", {}).get(origin(source.url), {})
                needed = (
                    result.get("reason") in {"fetch:" + k for k in REPAIR}
                    or state.get("operations", {}).get(source.source_binding, {}).get("kind") in REPAIR
                )
            except ValueError as exc:
                if str(exc) != "Access profile expired; prepare it again":
                    raise
                needed = True
            if not needed or attempt == request.max_session_repairs:
                break
            repair = request.session_repair
            seconds = min(repair.max_seconds, request.max_seconds - (time.monotonic() - started))
            remaining, byte_limit = request.max_requests - used_requests, request.max_total_bytes - used_bytes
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
                    # Already accounted; the outer handler adds only prior attempts once.
                    exc.session_metrics = {}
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
            # Renewal may consume the last file/request allowance. Persist its handoff
            # so a later invocation can retry the blocked file without another login.
            if (output / (name + ".sqlite3")).exists():
                with FileLock(output / (name + ".lock"), timeout=0):
                    checkpoint = FileStore(output, name)
                    try:
                        with checkpoint.db:
                            states = {**checkpoint.get("access", {}), **prepared["access"]}
                            checkpoint.set("access", states)
                            checkpoint.set("profile_revision", prepared["revision"])
                            if name == "attachments":
                                checkpoint.set("retry_verified_files", True)
                        if result is not None:
                            result["access"] = {"origin_states": states}
                    finally:
                        checkpoint.close()
            save()
        if result is None:
            raise ValueError("Associated repair exhausted its budget before collection could resume")
        result.update(
            session_repairs=receipts,
            requests_this_run=used_requests,
            response_bytes_this_run=used_bytes,
            elapsed_seconds=round(time.monotonic() - started, 3),
            **{counters[k]: v for k, v in used.items()},
        )
        if "native_access" in result:
            result["native_access"]["phase_requests"] = dict(phases)
        if name == "relations":
            result["ranges_committed_this_run"] = used_ranges
        save()
        if name == "relations":
            # Managed graph consumers compare the exported report with this receipt.
            # Final aggregate/renewal fields must belong to the same committed view.
            with FileLock(output / "relations.lock", timeout=0):
                checkpoint = FileStore(output, name)
                try:
                    with checkpoint.db:
                        checkpoint.set("report", result)
                    atomic_write(output / "report.json", json.dumps(result, indent=2))
                finally:
                    checkpoint.close()
        else:
            atomic_write(output / "report.json", json.dumps(result, indent=2))
        return result
    except (ValueError, OSError) as exc:
        child = getattr(exc, "session_metrics", {})
        exc.session_metrics = {
            "requests": used_requests + child.get("requests", 0),
            "response_bytes": used_bytes + child.get("response_bytes", 0),
        }
        save()
        raise
