from __future__ import annotations

from pathlib import Path
from uuid import uuid4
from .artifacts import summary, write_bundle
from .browser import import_har
from .discovery import Discovery
from .graph import Store
from .models import DiscoveryRequest, RecoveryRequest
from .recovery import resolve
from .explore import ExploreRequest, explore

from .state_paths import data_dir, runs_dir


async def execute(
    request: DiscoveryRequest,
    *,
    output: Path | None = None,
    state_dir: Path | None = None,
    har: Path | None = None,
):
    run_id = uuid4().hex
    store = Store(state_dir or data_dir())
    try:
        if isinstance(request, RecoveryRequest):
            if har:
                raise ValueError("HAR import is supported by discover/apis, not resolve")
            report = await resolve(request, store=store)
        elif isinstance(request, ExploreRequest):
            result, report = await explore(request, output or runs_dir() / run_id, har=har)
        else:
            discovery = Discovery(request)
            try:
                if har:
                    import_har(discovery, har)
                report = await discovery.run()
            finally:
                await discovery.transport.close()
        report["run_id"] = run_id
        store.save_run(run_id, report)
        artifacts = write_bundle(report, output or runs_dir() / run_id)
        result_summary = summary(report, artifacts)
        if isinstance(request, ExploreRequest):
            result_summary.update(
                {
                    k: result[k]
                    for k in (
                        "ui_states",
                        "ui_actions",
                        "dom_items",
                        "browser_engine",
                        "resumable",
                        "resumed",
                        "ui_pending_branches",
                        "ui_failed_branches",
                        "ui_frontier_status",
                        "ui_branches_this_run",
                    )
                }
            )
            result_summary["artifacts"].update(result["artifacts"])
            if "browser_renewal" in result:
                result_summary["browser_renewal"] = result["browser_renewal"]
            if "events" in result:
                result_summary["events"] = result["events"]
        return result_summary, report
    finally:
        store.close()
