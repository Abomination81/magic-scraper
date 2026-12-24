"""Resume the existing UI explorer from atomically committed browser branches."""

import asyncio
import hashlib
import json
import time
from heapq import heappop, heappush
from pathlib import Path

from filelock import FileLock, Timeout as LockTimeout

from .artifacts import atomic_write
from .batch import no_symlink
from .batch_spec import digest as full_digest
from .explore import Branch, Explorer, LimitReached
from .file_batch import repaired_states
from .recipes import canonical
from .ui_checkpoint import CheckpointLimit, UICheckpoint, validate
from .urls import clean, digest
from .native_download_spec import NativeHTTPFailure
from .native_retry import NativeRetries, clear_manual_holds
from .browser_inspection import BrowserContentFailure

RUN_LIMITS = {
    "max_browser_files",
    "max_browser_file_bytes",
    "max_browser_active_downloads",
    "max_browser_download_seconds",
    "max_states",
    "max_targets",
    "max_target_wait_seconds",
    "max_branches",
    "max_actions",
    "max_seconds",
    "max_requests",
    "max_total_bytes",
    "max_branches_per_run",
    "max_network_events",
    "max_checkpoint_bytes",
    "max_checkpoint_record_bytes",
    "max_validation_seconds",
    "timeout",
    "delay",
    "retry_failed",
    "max_session_repairs",
    "max_session_repair_attempts",
}
TRANSIENT = {
    "native_response_count_budget",
    "native_download_event_budget",
    "native_pending_event_budget",
    "native_retry_attempt_budget",
    "native_retry_requires_repair",
    "native_retry_manual_hold",
    "native_retry_wait",
    "browser_file_count_budget",
    "browser_file_byte_budget",
    "browser_file_active_budget",
    "browser_file_time_budget",
    "browser_file_validation_budget",
    "visual_canvas_count_budget",
    "visual_image_pixel_budget",
    "visual_image_count_budget",
    "visual_image_byte_budget",
    "visual_total_byte_budget",
    "visual_capture_time_budget",
    "visual_region_count_budget",
    "visual_region_scan_budget",
    "opportunity_limit",
    "unvisited_frontier",
    "state_budget",
    "action_budget",
    "request_budget",
    "captured_byte_budget",
    "run_time_budget",
    "branch_run_budget",
    "browser_request_event_budget",
    "browser_target_budget",
    "target_navigation_budget",
    "network_event_storage_budget",
    "checkpoint_byte_budget",
    "checkpoint_record_byte_budget",
}


def stable_request(values):
    result = {k: v for k, v in values.items() if k not in RUN_LIMITS}
    if result.get("visual_capture") is not None:
        result["visual_capture"] = {
            k: v for k, v in result["visual_capture"].items() if not k.startswith("max_")
        }
        if result["visual_capture"].get("ocr") is not None:
            result["visual_capture"]["ocr"] = {
                k: v for k, v in result["visual_capture"]["ocr"].items() if not k.startswith("max_")
            }
        if result["visual_capture"].get("regions") is not None:
            result["visual_capture"]["regions"] = {
                k: v for k, v in result["visual_capture"]["regions"].items() if not k.startswith("max_")
            }
    if result.get("native_downloads") is not None:
        result["native_downloads"] = {
            k: v for k, v in result["native_downloads"].items() if not k.startswith("max_")
        }
    if result.get("event_capture") is not None:
        result["event_capture"] = {
            k: v for k, v in result["event_capture"].items() if not k.startswith("max_")
        }
        if result["event_capture"].get("fetch_streams") is not None:
            result["event_capture"]["fetch_streams"] = {
                k: v for k, v in result["event_capture"]["fetch_streams"].items() if not k.startswith("max_")
            }
    if result.get("session_repair") is not None:
        result["session_repair"] = {
            k: v
            for k, v in result["session_repair"].items()
            if not k.startswith("max_") and k not in {"timeout", "delay"}
        }
    return result


class DurableExplorer(Explorer):
    def __init__(self, request, output, *, har=None, initial_access=None):
        from .browser_repair_spec import repair_transport
        from .collection_replay import profile_transport
        from .transport import Transport

        super().__init__(
            request,
            output,
            transport=repair_transport(request)
            if request.session_repair
            else profile_transport(request, Transport)
            if request.event_capture
            else None,
        )
        self.har, self.checkpoint = Path(har) if har else None, None
        self.static_done, self.root_id = False, ""
        self.replay_actions = {}
        self.branches_this_run = 0
        self.saved_access, self.saved_revision = {}, None
        self.totals = {"requests": 0, "response_bytes": 0, "actions": 0, "replay_steps": 0, "branches": 0}
        self.saved_totals = dict(self.totals)
        self.resumed = False
        self.initial_access = initial_access or {}
        self.native_retry = NativeRetries(self)
        from .browser_repair import BrowserRenewal

        self.renewal = BrowserRenewal(self) if request.session_repair else None
        self.event_artifact = None
        self.stream_catalog_state = None

    def candidates(self, state, path):
        if len(path) >= self.request.max_action_depth:
            self.defer("", "action_depth_limit", state_id=state["id"])
            return
        for action in super().candidates(state, path):
            self.replay_actions[action["id"]] = action
            yield action

    def contract(self):
        har_hash = None
        if self.har:
            no_symlink(self.har)
            with self.har.open("rb") as stream:
                har_hash = hashlib.file_digest(stream, "sha256").hexdigest()
        profile = self.discovery.transport.profile
        return {
            "codec": 1,
            "request_sha256": full_digest(canonical(stable_request(self.request.model_dump()))),
            "profile_identity": profile.data["id"] if profile else None,
            "har_sha256": har_hash,
        }

    def latest(self):
        return {item["action_id"]: item for item in self.transitions}

    def refill(self):
        pending = {entry[3][-1]["id"] for entry in self.frontier}
        latest = self.latest()
        for state in self.states.values():
            for action in self.candidates(state, state["path"]):
                key = action["id"]
                if key not in self.action_nodes:
                    if len(self.action_nodes) >= self.request.max_branches:
                        self.defer("", "opportunity_limit", state_id=state["id"])
                        break
                    node = self.discovery.graph.node(
                        "ui_action",
                        state["url"],
                        key=key,
                        label=action["kind"] + " " + action["name"],
                        state="candidate",
                        action=action,
                    )
                    self.action_nodes[key] = node
                    self.discovery.graph.link(state["node_id"], node, "offers_action")
                previous = latest.get(key, {})
                if (
                    key in pending
                    or previous.get("status") == "observed"
                    or previous.get("status") == "failed"
                    and not self.request.retry_failed
                    and not (self.renewal and self.renewal.allowed(key))
                ):
                    continue
                signature = digest(
                    json.dumps([action["control_id"], action["kind"], action["value"]], sort_keys=True)
                )
                priority = int(signature in self.choice_signatures)
                self.choice_signatures.add(signature)
                self.sequence += 1
                heappush(self.frontier, (priority, self.sequence, state["id"], state["path"] + [action]))
                pending.add(key)

    def persist(self):
        t = self.discovery.transport
        self.totals = {
            k: self.saved_totals[k] + v
            for k, v in {
                "requests": t.requests,
                "response_bytes": t.bytes,
                "actions": self.actions_executed,
                "replay_steps": self.replay_steps,
                "branches": self.branches_this_run,
            }.items()
        }
        self.checkpoint.save(self)

    async def walk(self, browser):
        while not self.root_id:
            if (
                not self.request.retry_failed
                and not (self.renewal and self.renewal.allowed("root"))
                and any(
                    d["reason"].startswith("browser_download:") and not d.get("action_id")
                    for d in self.deferred
                )
            ):
                raise LimitReached("browser_content_requires_repair")
            await self.native_retry.ready("root")
            if self.renewal:
                self.renewal.begin("root")
            try:
                async with Branch(self, browser) as branch:
                    await self.bootstrap(branch)
                    root = await self.snapshot(branch)
                    self.register(root, [])
                    self.root_id = root["id"]
                self.native_retry.succeeded("root")
                if self.renewal:
                    self.renewal.finish("root", "observed")
            except NativeHTTPFailure as exc:
                self.native_retry.failed("root", exc)
                self.defer("", exc.evidence["reason"])
                if self.renewal:
                    self.renewal.finish("root", "failed", exc.evidence["reason"])
            except BrowserContentFailure as exc:
                self.defer("", str(exc), capture_ids=exc.capture_ids)
                if self.renewal:
                    self.renewal.finish("root", "failed", str(exc))
                self.persist()
                raise LimitReached("browser_content_requires_repair") from exc
            self.persist()
        while self.frontier:
            self.check_budget()
            if self.branches_this_run >= self.request.max_branches_per_run:
                raise LimitReached("branch_run_budget")
            if len(self.states) >= self.request.max_states:
                raise LimitReached("state_budget")
            await self.native_retry.ready(self.frontier[0][3][-1]["id"])
            entry = heappop(self.frontier)
            _, _, parent, path = entry
            action = path[-1]
            transition = {
                "action_id": action["id"],
                "from_state": parent,
                "to_state": None,
                "status": "pending",
            }
            self.transitions.append(transition)
            if self.renewal:
                self.renewal.begin(action["id"])
            try:
                async with Branch(self, browser) as branch:
                    await self.bootstrap(branch, replay=True)
                    current = await self.snapshot(branch)
                    for index, step in enumerate(path):
                        if current["id"] != step["parent_state"]:
                            raise ValueError("replay_state_changed")
                        await self.perform(branch, step, replay=index < len(path) - 1)
                        current = await self.snapshot(branch)
                    self.register(current, path)
                    transition.update(to_state=current["id"], status="observed")
                    self.discovery.graph.link(
                        self.action_nodes[action["id"]],
                        self.states[current["id"]]["node_id"],
                        "leads_to_state",
                    )
                self.native_retry.succeeded(action["id"])
            except (LimitReached, asyncio.CancelledError):
                transition["status"] = "budget_exhausted"
                heappush(self.frontier, entry)
                raise
            except NativeHTTPFailure as exc:
                retry = self.native_retry.failed(action["id"], exc)
                transition.update(
                    status="retry_wait" if retry["status"] == "pending" else "failed",
                    reason=exc.evidence["reason"],
                    native_response_ids=exc.evidence["response_ids"],
                )
                if retry["status"] == "pending":
                    heappush(self.frontier, entry)
                self.defer(action["id"], exc.evidence["reason"], state_id=parent)
            except Exception as exc:
                if self.limit_reason:
                    transition["status"] = "budget_exhausted"
                    heappush(self.frontier, entry)
                    raise LimitReached(self.limit_reason) from exc
                transition.update(
                    status="failed", reason=str(exc) if isinstance(exc, ValueError) else type(exc).__name__
                )
                if isinstance(exc, BrowserContentFailure):
                    transition["browser_file_ids"] = exc.capture_ids
                self.defer(action["id"], transition["reason"], state_id=parent)
            finally:
                if self.renewal:
                    self.renewal.finish(action["id"], transition["status"], transition.get("reason", ""))
            self.branches_this_run += 1
            self.persist()

    def save(self):
        self.states = dict(sorted(self.states.items()))
        self.dom_items = dict(sorted(self.dom_items.items()))
        self.discovery.graph.nodes = dict(sorted(self.discovery.graph.nodes.items()))
        self.discovery.graph.edges = dict(sorted(self.discovery.graph.edges.items()))
        self.discovery.graph.evidence = dict(sorted(self.discovery.graph.evidence.items()))
        self.discovery.catalog.operations = dict(sorted(self.discovery.catalog.operations.items()))
        # State files and reports are derived; remove only orphaned generated state files.
        states = self.output / "states"
        no_symlink(states)
        states.mkdir(exist_ok=True)
        for path in states.glob("*.json"):
            no_symlink(path)
            if (
                len(path.stem) == 24
                and all(c in "0123456789abcdef" for c in path.stem)
                and path.stem not in self.states
            ):
                path.unlink()
        for key, state in self.states.items():
            no_symlink(states / (key + ".json"))
            atomic_write(states / (key + ".json"), json.dumps(clean(state), indent=2, sort_keys=True))
        # The legacy export's generic caveat is replaced by the current durable contract.
        result, report = super().save()
        latest = self.latest()
        failed = sum(t["status"] == "failed" for t in latest.values())
        omitted = any(d["reason"] == "opportunity_limit" for d in self.deferred)
        status = (
            "exhausted" if self.root_id and not self.frontier and not failed and not omitted else "partial"
        )
        report["ui"].update(
            resumable=True,
            resumed=self.resumed,
            frontier_status=status,
            pending_branches=len(self.frontier),
            failed_branches=failed,
            branches_this_run=self.branches_this_run,
            totals=self.totals,
            checkpoint_generation=self.checkpoint.get("generation", 0),
            checkpoint_bytes=self.checkpoint.get("bytes", 0),
        )
        report["ui"]["limitations"] = [
            v for v in report["ui"]["limitations"] if "cross-run UI-frontier" not in v
        ] + [
            "The committed eligible UI frontier resumes across runs; scope/capture-policy changes require a new generation.",
            "Replay requires matching DOM fingerprints. Failed or changed paths remain explicit; whole-site/state-space completeness is not proven.",
            "Checkpoint and browser state remain bounded in memory; static HTTP discovery retains its existing per-pass limits.",
        ]
        report["coverage"].update(ui_frontier_status=status, ui_failed_branches=failed)
        report["ui"]["stop_reason"] = self.limit_reason
        if self.events:
            report["ui"]["events"] = self.events.report()
            report["coverage"]["capture_incomplete"] = (
                bool(report["coverage"].get("capture_incomplete"))
                or not self.events.report()["capture_complete"]
            )
            result["events"] = self.events.report()
            result["artifacts"]["event_records"] = self.event_artifact
            result["artifacts"].update(self.events.stream_artifacts)
        if self.renewal:
            report["ui"]["browser_renewal"] = self.renewal.report()
            result["browser_renewal"] = self.renewal.report()
        from .artifacts import write_bundle

        result["artifacts"].update(write_bundle(json.loads(canonical(report)), self.output))
        atomic_write(
            self.output / "dom-items.jsonl",
            "".join(canonical(clean(item)) + "\n" for item in self.dom_items.values()),
        )
        atomic_write(self.output / "ui-report.json", json.dumps(clean(report["ui"]), indent=2))
        result.update(
            resumable=True,
            resumed=self.resumed,
            ui_pending_branches=len(self.frontier),
            ui_failed_branches=failed,
            ui_frontier_status=status,
            ui_branches_this_run=self.branches_this_run,
        )
        result["coverage"] = report["coverage"]
        result["artifacts"]["ui-checkpoint"] = str(self.output / "ui.sqlite3")
        return result, report

    def browse_complete(self):
        return bool(
            self.root_id
            and not self.frontier
            and not (self.renewal and self.renewal.state["targets"])
            and (not self.request.static_discovery or self.static_done)
        )

    async def browse(self):
        if self.browse_complete():
            return
        if getattr(self.discovery.transport, "local_only", False):
            from .collection_replay import EXPIRED

            raise ValueError(EXPIRED)
        if self.renewal and (self.renewal.expired() or self.renewal.selected()):
            recovered = await self.renewal.recover()
            if not recovered and self.renewal.expired():
                raise LimitReached(self.renewal.stop_reason)
            if not recovered and self.discovery.transport.closed:
                self.limit_reason = self.renewal.stop_reason
                return
        while True:
            held = None
            if not self.root_id or self.frontier:
                previous_engine = self.runtime.selected
                try:
                    async with self.runtime as runtime:
                        if previous_engine and previous_engine != runtime.selected:
                            raise ValueError("UI browser engine changed; use a new directory")
                        self.discovery.transport.engines.add(runtime.selected)
                        await self.walk(runtime.browser)
                except LimitReached as exc:
                    if str(exc) not in {"browser_content_requires_repair", "native_retry_requires_repair"}:
                        raise
                    held = exc
            # Browser contexts and their runtime are closed before relinquishing
            # the profile lease. The durable UI lock remains held throughout.
            if self.renewal and await self.renewal.recover():
                continue
            if held:
                raise held
            if self.renewal and self.renewal.stop_reason:
                self.limit_reason = self.renewal.stop_reason
            return

    async def run(self):
        if (
            getattr(self.discovery.transport, "local_only", False)
            and not (self.output / "ui.sqlite3").exists()
        ):
            from .collection_replay import EXPIRED

            raise ValueError(EXPIRED)
        no_symlink(self.output)
        self.output.mkdir(parents=True, exist_ok=True, mode=0o700)
        no_symlink(self.output / "ui.lock")
        try:
            lock = FileLock(self.output / "ui.lock", timeout=0)
            lock.acquire()
        except LockTimeout:
            raise ValueError("UI exploration output is busy") from None
        try:
            if not (self.output / "ui.sqlite3").exists() and any(
                p.name != "ui.lock" for p in self.output.iterdir()
            ):
                raise ValueError("Choose an empty exploration output directory or an existing UI checkpoint")
            self.checkpoint = UICheckpoint(self.output, self.request)
            contract = self.contract()
            old = self.checkpoint.get("contract")
            if old is not None and old != contract:
                raise ValueError(
                    "UI scope, capture policy, bootstrap, HAR or access identity changed; use a new directory"
                )
            with self.checkpoint.db:
                if old is None:
                    self.checkpoint.set("contract", contract)
            if self.request.event_capture:
                from .event_store import EventStore

                self.events = EventStore(self.output, self.request.event_capture, contract)
            self.resumed = self.checkpoint.load(self)
            if self.request.visual_capture is not None:
                from .visual_capture import prune

                prune(self)
            if self.request.capture_browser_files:
                from .browser_files import prune_files

                prune_files(self)
            t = self.discovery.transport
            if self.resumed:
                self.saved_totals = dict(self.totals)
                states = {**self.saved_access, **t.access.states}
                revision = t.profile.data["revision"] if t.profile else None
                if (self.request.retry_failed or revision != self.saved_revision) and (
                    not t.profile
                    or t.profile.data.get("credential_policy", "legacy_origin") == "legacy_origin"
                ):
                    states = repaired_states(states)
                t.access.states = states
            elif self.har:
                from .browser import import_har

                import_har(self.discovery, self.har)
            self.network_offset = len(self.network)
            t.access.states.update(self.initial_access)
            if self.request.retry_failed:
                t.access.states = clear_manual_holds(t.access.states)
            self.deferred = [d for d in self.deferred if d["reason"] not in TRANSIENT]
            if self.renewal:
                self.renewal.restore()
            self.refill()
            if getattr(t, "local_only", False) and not self.browse_complete():
                from .collection_replay import EXPIRED

                raise ValueError(EXPIRED)
            if self.events:
                self.events.recover()
            self.started = time.monotonic()
            try:
                self.persist()
                async with asyncio.timeout(self.request.max_seconds):
                    if self.request.visual_capture is not None:
                        from .visual_capture import repair

                        await repair(self)
                    await self.browse()
                    if (
                        self.request.static_discovery
                        and not self.static_done
                        and not self.discovery.transport.closed
                    ):
                        for seed in self.request.seed_urls:
                            self.discovery.enqueue(seed)
                        await self.discovery.drain()
                        self.static_done = True
            except (LimitReached, TimeoutError) as exc:
                self.limit_reason = str(exc) if isinstance(exc, LimitReached) else "run_time_budget"
                self.defer("", self.limit_reason)
            except CheckpointLimit as exc:
                self.limit_reason = str(exc)
                self.checkpoint.load(self)
                self.defer("", self.limit_reason)
            except Exception as exc:
                self.limit_reason = self.limit_reason or (
                    str(exc) if isinstance(exc, ValueError) else "browser_failure:" + type(exc).__name__
                )
                self.defer("", self.limit_reason)
            finally:
                await self.discovery.transport.close()
            if self.events:
                if self.limit_reason:
                    self.events.issue(self.limit_reason)
                self.event_artifact = self.events.export(self.discovery)
                from .stream_catalog import synchronize

                synchronize(self)
            try:
                self.persist()
            except CheckpointLimit as exc:
                self.limit_reason = str(exc)
                self.checkpoint.load(self)
            validate(self)
            return self.save()
        finally:
            if self.events:
                self.events.close()
            if self.checkpoint:
                self.checkpoint.close()
            lock.release()
