"""Start resumable acquisition runs from compact MCP inputs."""

import asyncio
import json

from filelock import FileLock, Timeout as LockTimeout

from .acquisition import acquire_site
from .acquisition_spec import AcquisitionRequest
from .artifacts import atomic_write
from .batch import no_symlink
from .keychain_results import brief, encode, load_index, run_path, save_index, start_run, write_sections
from .models import utcnow
from .urls import safe_url

_active = {}


def collection_request(
    url,
    *,
    max_requests=100,
    max_depth=1,
    max_seconds=120,
    files=True,
    browser=False,
    allowed_hosts=None,
    access_profile=None,
    allow_private=False,
):
    if not 1 <= max_requests <= 5000 or not 1 <= max_seconds <= 3600:
        raise ValueError("Use 1–5000 requests and 1–3600 seconds per run")
    scope = dict(
        url=url,
        allowed_hosts=allowed_hosts or [],
        access_profile=access_profile or None,
        allow_private=allow_private,
    )
    readers = {}
    if files:
        readers = dict(
            delimited={},
            spreadsheet={},
            jsonlines={},
            jsondocuments={},
            archive={
                "max_member_bytes": 64_000_000,
                "max_expanded_bytes": 256_000_000,
                "max_expanded_bytes_per_run": 256_000_000,
            },
        )
    return AcquisitionRequest(
        discovery={
            **scope,
            "max_depth": max_depth,
            "max_requests": max_requests,
            "max_resources_per_run": max_requests,
            "conventional_documents": False,
        },
        max_requests=max_requests,
        max_seconds=max_seconds,
        max_total_bytes=128_000_000,
        max_stages_per_run=30,
        downloads={"max_file_bytes": 64_000_000},
        download_files=files,
        extract_pdf=files,
        extract_parquet=files,
        documents={"tables": "off", "retain_previews": False},
        **readers,
        browser_jobs=[
            {
                **scope,
                "max_states": 8,
                "max_actions": 20,
                "max_seconds": min(60, max_seconds),
                "max_requests": max_requests,
            }
        ]
        if browser
        else [],
    )


def publish(path, report):
    # Expose only the acquisition's own pinned JSONL outputs, never input paths or private replay templates.
    sections, sources = {}, []
    jobs_file = path / "acquisition" / "jobs.jsonl"
    no_symlink(jobs_file)
    with jobs_file.open(encoding="utf8") as stream:
        for job_number, line in enumerate(stream, 1):
            job = json.loads(line)
            result = job["result"] or {}
            row = dict(
                job=job["id"],
                kind=job["kind"],
                status=job["status"],
                reason=result.get("reason", ""),
                sections=[],
            )
            source_url = job.get("spec", {}).get("url")
            if source_url:
                row["url"] = safe_url(source_url)
            for key, receipt in job["artifacts"].items():
                original = result.get("artifacts", {}).get(key)
                if not isinstance(original, dict) or "rows" not in original:
                    continue
                if not original.get("path", "").endswith(".jsonl"):
                    continue
                if any(original.get(k) != receipt[k] for k in ("sha256", "bytes")):
                    raise ValueError("Acquired dataset disagrees with its snapshot")
                name = f"{job['kind']}_{job_number}_{key}"
                sections[name] = dict(receipt, rows=original["rows"])
                row["sections"].append(name)
            sources.append(row)
    sections = {**write_sections(path, {"sources": sources}), **sections}
    for name in ("issues", "associations", "handoffs", "jobs"):
        if name in report["artifacts"]:
            sections[name] = report["artifacts"][name]
    summary = {k: v for k, v in report.items() if k not in ("artifacts", "limitations", "schema_version")}
    summary["report"] = str(path / "acquisition" / "acquisition-report.json")
    summary["dataset_count"] = sum(name.endswith("_dataset") for name in sections)
    if not summary["dataset_count"]:
        summary["hint"] = (
            "No dataset was extracted. Inspect sources and issues. For ordinary HTML use scrape."
        )
    return save_index(path, summary, sections)


async def _worker(path, request):
    try:
        report = await acquire_site(request, path / "acquisition")
        publish(path, report)
    except asyncio.CancelledError:
        save_index(path, {"status": "interrupted", "resumable": True}, {})
        raise
    except Exception as exc:
        save_index(
            path,
            {
                "status": "failed",
                "error": type(exc).__name__,
                "hint": "Check access profile, permissions and saved checkpoint integrity.",
            },
            {},
        )


def _schedule(path, request):
    if len(_active) >= 3:
        raise ValueError("Three collections already running in this server")
    lock = FileLock(path / "worker.lock", thread_local=False)
    try:
        lock.acquire(timeout=0)
    except LockTimeout:
        return {"run_id": path.name, "status": "already_running"}
    try:
        index = save_index(
            path,
            {"status": "running", "started_at": utcnow(), "hint": "Poll collection_job with this run_id."},
            {},
        )
        task = asyncio.create_task(_worker(path, request))
        _active[path.name] = task
    except BaseException:
        lock.release()
        raise

    def finished(_):
        _active.pop(path.name, None)
        lock.release()

    task.add_done_callback(finished)
    return brief(index)


def launch(request):
    path = start_run()
    atomic_write(path / "request.json", encode(request.runnable_spec()))
    return _schedule(path, request)


async def manage(run_id, action):
    path = run_path(run_id)
    spec = path / "request.json"
    no_symlink(spec)
    if not spec.is_file():
        raise ValueError("Expected a collect_site run_id")
    task = _active.get(run_id)
    if action == "cancel":
        if task is None:
            return {"run_id": run_id, "status": "not_running_in_this_server"}
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        save_index(path, {"status": "cancelled", "resumable": True}, {})
    elif action == "resume":
        if task is not None:
            return {"run_id": run_id, "status": "already_running"}
        return _schedule(path, AcquisitionRequest.model_validate_json(spec.read_bytes()))
    index = load_index(path)
    if index["status"] == "running" and task is None:
        try:
            with FileLock(path / "worker.lock", timeout=0):
                index = load_index(path)
                if index["status"] == "running":
                    return {"run_id": run_id, "status": "interrupted", "resumable": True}
        except LockTimeout:
            pass
    return brief(index)
