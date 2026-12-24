"""Build the UI report and export the observed exploration artifacts."""

import json
import time

from ..artifacts import atomic_write, summary, write_bundle
from ..urls import clean


def save_report(explorer):
    report = explorer.discovery.report()
    for _, _, parent, path in explorer.frontier:
        explorer.defer(path[-1]["id"], "unvisited_frontier", state_id=parent)
    ui = {
        "states": list(explorer.states.values()),
        "transitions": explorer.transitions,
        "network": explorer.network,
        "deferred": explorer.deferred,
        "engine": explorer.runtime.selected,
        "capabilities": explorer.runtime.notes,
        "actions_executed": explorer.actions_executed,
        "replay_steps": explorer.replay_steps,
        "state_count": len(explorer.states),
        "dom_item_count": len(explorer.dom_items),
        "whole_state_space_complete": False,
        "limits": {k: v for k, v in explorer.request.model_dump().items() if k.startswith("max_")},
        "limitations": [
            "Only observed DOM states and eligible bounded action paths are covered.",
            "Closed shadow roots, canvas semantics, complex authentication, and arbitrary JS event targets need additional adapters.",
            "Network bytes count captured JSON/document responses and inventory data, not all browser transfers; unknown-size bodies buffer in the browser before capture checks.",
            "Fresh browser contexts replay each branch; named profiles can restore state, but cross-run UI-frontier resume is not implemented.",
            "DOM items are observed text/cells with provenance, not verified complete datasets.",
        ],
    }
    if explorer.request.discover_popups:
        unresolved = sum(n.get("target_pending", False) and not n.get("blocked") for n in explorer.network)
        ui.update(
            discover_popups=True,
            target_count=len({t["id"] for s in explorer.states.values() for t in s["targets"]}),
            unresolved_target_requests=unresolved,
            target_attribution_complete=not unresolved,
        )
        ui["limitations"].append(
            "Target identities bind creation action, creator, window name and first observed URL. Indistinguishable simultaneous windows are ambiguous; arbitrary delayed scripts are not proven causal effects of an action."
        )
    if explorer.request.visual_capture is not None:
        from ..visual_capture import incomplete

        visual_incomplete = incomplete(explorer)
        report["coverage"]["capture_incomplete"] = (
            bool(report["coverage"].get("capture_incomplete")) or visual_incomplete
        )
        ui["visual_capture"] = {
            "observed_captures_complete": not visual_incomplete,
            "images": len(explorer.visual_assets),
            "bytes": sum(a["file"]["bytes"] for a in explorer.visual_assets.values()),
            "policy": explorer.request.visual_capture.model_dump(),
            "scope": "Composited visible canvas rectangles in observed viewports",
            "ocr_structure_verified": False,
        }
        ui["limitations"].append(
            "Rendered crops preserve observed pixels. OCR is approximate; off-screen content, visual-only controls, chart semantics and table structure are not proven complete."
        )
    report["ui"] = clean(ui)
    if explorer.request.native_downloads is not None:
        ui["native_downloads"] = {
            "response_count": len(explorer.native_responses),
            "download_event_count": len(explorer.native_download_events),
            "responses_without_resolved_target": sum(
                not v["target_id"] for v in explorer.native_responses.values()
            ),
            "metadata_complete": not any(
                v.get("metadata_incomplete") for v in explorer.native_responses.values()
            ),
            "retry_branches": list(explorer.native_retries.values()),
            "policy": explorer.request.native_downloads.model_dump(),
            "limitations": [
                "HTTP metadata does not prove a complete or valid payload; content readers validate saved files separately.",
                "Download-to-response links are candidates, ambiguous, unmatched or not applicable; URL matching does not prove a unique network join.",
                "Automatic retries replay eligible read branches. Authentication repair and CAPTCHA solving are separate capabilities.",
            ],
        }
        report["ui"] = clean(ui)
    report["status"] = "partial" if explorer.states else "unavailable"
    report["coverage"].update(
        ui_states=len(explorer.states),
        ui_frontier_remaining=len(explorer.frontier),
        ui_transitions_observed=sum(t["status"] == "observed" for t in explorer.transitions),
        whole_state_space_complete=False,
    )
    report["metrics"]["elapsed_seconds"] = round(time.monotonic() - explorer.started, 3)
    artifacts = write_bundle(report, explorer.output)
    if explorer.request.native_downloads is not None:
        from ..native_download_state import export_native

        artifacts.update(export_native(explorer))
    for name, value in (
        ("ui-report.json", ui),
        (
            "ui-controls.json",
            [
                dict(state_id=s["id"], **c)
                for s in explorer.states.values()
                for f in s["frames"]
                for c in f["controls"]
            ],
        ),
    ):
        atomic_write(explorer.output / name, json.dumps(clean(value), indent=2))
        artifacts[name] = str(explorer.output / name)
    atomic_write(
        explorer.output / "dom-items.jsonl",
        "".join(json.dumps(clean(x), ensure_ascii=False) + "\n" for x in explorer.dom_items.values()),
    )
    artifacts["dom-items.jsonl"] = str(explorer.output / "dom-items.jsonl")
    if explorer.request.capture_browser_files:
        from ..browser_files import export_files

        artifacts["browser_files"] = export_files(explorer)
        ui["browser_files"] = list(explorer.browser_files.values())
        inspected = [
            v["inspection"] for v in explorer.browser_files.values() if v.get("inspection") is not None
        ]
        if inspected:
            ui["browser_file_inspection"] = dict(
                version=1,
                inspected=len(inspected),
                eligible=sum(v["eligible"] for v in inspected),
                quarantined=sum(not v["eligible"] for v in inspected),
                legacy_uninspected=len(explorer.browser_files) - len(inspected),
            )
        ui["browser_file_bytes_this_run"] = explorer.browser_file_bytes
        ui["browser_file_events_this_run"] = explorer.browser_file_events
        report["ui"] = clean(ui)
        atomic_write(explorer.output / "ui-report.json", json.dumps(clean(ui), indent=2))
        artifacts.update(write_bundle(report, explorer.output))
    if explorer.request.visual_capture is not None:
        from ..visual_capture import export

        artifacts.update(export(explorer))
    result = summary(report, artifacts)
    result.update(
        ui_states=len(explorer.states),
        ui_actions=explorer.actions_executed,
        dom_items=len(explorer.dom_items),
        browser_engine=explorer.runtime.selected,
    )
    return result, report
