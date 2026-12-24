"""Bounded browser state exploration with replayable paths and action-linked evidence."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from heapq import heappop, heappush
from pathlib import Path

from .artifacts import atomic_write
from .browser_runtime import BrowserRuntime
from .discovery import Discovery
from .exploration.branch import Branch
from .exploration.policy import (
    DANGER as DANGER,
    READ_BUTTON as READ_BUTTON,
    ExploreRequest,
    LimitReached,
    control_choices as _control_choices,
    post_is_read as post_is_read,
)
from .exploration.reporting import save_report as _save_report
from .ui_dom import FRAME_SELECTOR, INVENTORY
from .urls import SECRET, clean, digest, normalize_url, safe_url


def fingerprint(frames, targets=None):
    structural = []
    for f in frames:
        controls = [
            {
                k: c[k]
                for k in (
                    "id",
                    "name",
                    "type",
                    "form",
                    "href",
                    "visible",
                    "disabled",
                    "expanded",
                    "selected",
                    "checked",
                    "open",
                    "value_fingerprint",
                    "selected_values",
                    "options",
                    "scroll",
                )
            }
            for c in f["controls"]
        ]
        structural.append(
            dict(
                url=safe_url(f["url"]),
                path=f["frame_path"],
                controls=clean(controls),
                content=f["content_fingerprint"],
                links=clean(f["links"]),
                items=f["items"],
            )
        )
        if "target_id" in f:
            structural[-1]["target_id"] = f["target_id"]
        if "visual" in f:
            structural[-1]["visual"] = [
                {k: v for k, v in item.items() if k != "asset_id"} for item in f["visual"]
            ]
    value = structural if targets is None else {"frames": structural, "targets": targets}
    return digest(json.dumps(value, sort_keys=True, ensure_ascii=False))


class Explorer:
    branch_class = Branch
    discovery_class = Discovery

    def __init__(self, request: ExploreRequest, output: Path, *, transport=None):
        self.request, self.output = request, output.expanduser().absolute()
        self.discovery = self.discovery_class(request, transport=transport)
        self.states = {}
        self.transitions = []
        self.network = []
        self.native_responses, self.native_download_events, self.native_retries = {}, {}, {}
        self.network_offset = 0
        self.network_events_this_run = 0
        self.deferred = []
        self.frontier = []
        self.choice_signatures = set()
        self.sequence = 0
        self.action_nodes = {}
        self.dom_items = {}
        self.browser_files = {}
        self.visual_assets = {}
        self.browser_file_bytes = 0
        self.browser_file_events = 0
        self.events = None
        self.actions_executed = self.replay_steps = 0
        self.limit_reason = ""
        self.runtime = BrowserRuntime(
            "chromium"
            if request.visual_capture is not None and request.browser == "auto"
            else request.browser,
            popups=request.discover_popups,
            downloads=request.capture_browser_files,
            streams=bool(request.event_capture and request.event_capture.fetch_streams is not None),
        )
        self.started = time.monotonic()
        self.html_seen = set()

    def defer(self, action, reason, **details):
        item = {"action_id": action, "reason": reason, **clean(details)}
        if item not in self.deferred and len(self.deferred) < 10000:
            self.deferred.append(item)

    def check_budget(self):
        if self.limit_reason:
            raise LimitReached(self.limit_reason)
        if self.discovery.transport.requests >= self.request.max_requests:
            raise LimitReached("request_budget")
        if self.discovery.transport.bytes >= self.request.max_total_bytes:
            raise LimitReached("captured_byte_budget")
        if self.actions_executed >= self.request.max_actions:
            raise LimitReached("action_budget")

    async def frame_path(self, frame):
        path = []
        while frame.parent_frame:
            element = await frame.frame_element()
            path.insert(0, await element.evaluate(FRAME_SELECTOR))
            frame = frame.parent_frame
        return path

    async def snapshot(self, branch):
        if branch.targets:
            return await branch.targets.snapshot(self)
        return await self.snapshot_page(branch, branch.page)

    def _inventory_proof(self, url, snap):
        encoded = json.dumps(snap).encode()
        self.discovery.transport.bytes += len(encoded)
        if self.discovery.transport.bytes > self.request.max_total_bytes:
            raise LimitReached("captured_byte_budget")
        return self.discovery.graph.proof(
            url, "ui_dom_inventory", content_hash=hashlib.sha256(encoded).hexdigest()
        )

    def _inspect_frame_html(self, branch, url, node, html):
        encoded = html.encode()
        if len(encoded) > self.request.max_response_bytes:
            self.defer(branch.active["action_id"], "dom_html_size_limit")
        else:
            html_hash = hashlib.sha256(encoded).hexdigest()
            if (url, html_hash) not in self.html_seen:
                self.html_seen.add((url, html_hash))
                self.discovery.inspect_html(html, url, 0, node, html_hash)

    async def snapshot_page(self, branch, page, *, target_id=None, frame_budget=None, control_budget=None):
        frames = []
        remaining = self.request.max_controls if control_budget is None else control_budget
        for index, frame in enumerate(page.frames):
            if index >= (self.request.max_frames if frame_budget is None else frame_budget):
                self.defer(branch.active["action_id"], "frame_limit")
                break
            url = (
                frame.url
                if frame.url.startswith("http")
                else (frame.parent_frame.url if frame.parent_frame else self.request.url)
            )
            if target_id is not None and not frame.url.startswith(("http://", "https://")):
                inherited = await frame.evaluate("document.baseURI")
                if inherited.startswith(("http://", "https://")):
                    url = inherited
            if not self.discovery.transport.in_scope(url):
                self.defer(branch.active["action_id"], "frame_out_of_scope", url=safe_url(url))
                continue
            snap = await frame.evaluate(
                INVENTORY,
                dict(
                    controls=max(0, remaining),
                    options=self.request.max_options,
                    items=self.request.max_dom_items,
                    itemChars=2000,
                    textChars=self.request.max_text_chars,
                    nodes=10000,
                    formSelectors=list(self.request.form_values),
                    clickSelectors=self.request.click_selectors,
                ),
            )
            snap["frame_path"] = await self.frame_path(frame)
            snap["url"] = url
            if target_id is not None:
                snap["target_id"] = target_id
            for c in snap["controls"]:
                c["frame_path"] = snap["frame_path"]
                c["id"] = digest(
                    json.dumps(
                        [snap["frame_path"], c["selector"], c["tag"], c["role"], c["type"], c["field"]]
                    )
                )
                if target_id is not None:
                    c["target_id"] = target_id
                    c["id"] = digest(json.dumps([self.request.url, target_id, c["id"]]))
            remaining -= len(snap["controls"])
            for key, value in snap["limits"].items():
                if value:
                    self.defer(branch.active["action_id"], key, frame=safe_url(url), count=value)
            proof = self._inventory_proof(url, snap)
            node = self.discovery.graph.node(
                "page" if not frame.parent_frame else "frame",
                url,
                state="observed",
                evidence=proof,
                rendered=True,
            )
            if (url, "page") not in self.discovery.visited:
                self.discovery.pages += 1
            self.discovery.visited.add((url, "page"))
            self.discovery.visited.add((url, "frame"))
            for link in snap["links"]:
                try:
                    self.discovery.enqueue(
                        normalize_url(link["href"], url), 1, "page", node, "ui_links_to", proof
                    )
                except ValueError:
                    pass
            self._inspect_frame_html(branch, url, node, await frame.content())
            if self.request.visual_capture is not None:
                from .visual_capture import capture

                snap["visual"] = await capture(self, branch, page, frame)
            frames.append(snap)
        return {"id": fingerprint(frames), "url": safe_url(page.url), "frames": frames}

    def candidates(self, state, path):
        for frame in state["frames"]:
            for c in frame["controls"]:
                common = dict(
                    control_id=c["id"], selector=c["selector"], frame_path=c["frame_path"], name=c["name"]
                )
                if "target_id" in c:
                    common["target_id"] = c["target_id"]
                reason, choices = _control_choices(self, c, path)
                if reason:
                    self.defer("", reason, state_id=state["id"], control_id=c["id"], name=c["name"])
                for kind, value in choices:
                    action = {**common, "kind": kind, "value": value, "parent_state": state["id"]}
                    action["id"] = digest(json.dumps(action, sort_keys=True))
                    yield action

    def register(self, state, path):
        if state["id"] in self.states:
            return False
        if len(self.states) >= self.request.max_states:
            raise LimitReached("state_budget")
        state["path"] = path
        self.states[state["id"]] = state
        proof = self.discovery.graph.proof(state["url"], "ui_state", state["id"], content_hash=state["id"])
        node = self.discovery.graph.node(
            "ui_state",
            state["url"],
            key=state["id"],
            label=f"UI state {len(self.states)}",
            state="observed",
            evidence=proof,
            state_id=state["id"],
            action_depth=len(path),
        )
        state["node_id"] = node
        target_nodes = {}
        for target in state.get("targets", []):
            target_node = self.discovery.graph.node(
                "ui_target",
                target["url"],
                key=digest(json.dumps([self.request.url, target["id"]])),
                label=target["name"] or target["id"],
                state="observed",
                evidence=proof,
                target=target,
            )
            self.discovery.graph.link(node, target_node, "contains_target", proof)
            target_nodes[target["id"]] = target_node
            action_node = self.action_nodes.get(target["created_action"])
            if action_node:
                self.discovery.graph.link(action_node, target_node, "opens_target", proof)
        for target in state.get("targets", []):
            if target["opener"]:
                self.discovery.graph.link(
                    target_nodes[target["opener"]], target_nodes[target["id"]], "opens_window", proof
                )
        for frame in state["frames"]:
            for c in frame["controls"]:
                control = self.discovery.graph.node(
                    "ui_control",
                    frame["url"],
                    key=c["id"],
                    label=c["name"] or c["selector"],
                    state="observed",
                    evidence=proof,
                    **c,
                )
                self.discovery.graph.link(node, control, "contains_control", proof)
            for item in frame["items"]:
                key = digest(json.dumps([frame["url"], frame["frame_path"], item], sort_keys=True))
                if "target_id" in frame:
                    key = digest(json.dumps([frame["target_id"], key]))
                    item = {**item, "target_id": frame["target_id"]}
                self.dom_items.setdefault(
                    key, {"id": key, "url": safe_url(frame["url"]), "state_ids": [], **item}
                )["state_ids"].append(state["id"])
        atomic_write(self.output / "states" / (state["id"] + ".json"), json.dumps(clean(state), indent=2))
        for action in self.candidates(state, path):
            if len(self.action_nodes) >= self.request.max_branches:
                self.defer("", "opportunity_limit", state_id=state["id"])
                break
            action_node = self.discovery.graph.node(
                "ui_action",
                state["url"],
                key=action["id"],
                label=action["kind"] + " " + action["name"],
                state="candidate",
                action=action,
            )
            self.action_nodes[action["id"]] = action_node
            self.discovery.graph.link(node, action_node, "offers_action")
            if len(path) >= self.request.max_action_depth:
                self.defer(action["id"], "action_depth_limit", state_id=state["id"])
            else:
                signature = digest(
                    json.dumps([action["control_id"], action["kind"], action["value"]], sort_keys=True)
                )
                priority = int(signature in self.choice_signatures)
                self.choice_signatures.add(signature)
                self.sequence += 1
                heappush(self.frontier, (priority, self.sequence, state["id"], path + [action]))
        return True

    async def perform(self, branch, action, *, replay):
        self.check_budget()
        branch.active = {"action_id": action["id"], "phase": "replay" if replay else "exploration"}
        page = branch.targets.activate(action["target_id"], branch.active) if branch.targets else branch.page
        scope = page
        for selector in action["frame_path"]:
            scope = scope.frame_locator(selector)
        target = scope.locator(action["selector"])
        self.actions_executed += 1
        self.replay_steps += int(replay)
        kind, value = action["kind"], action["value"]
        if kind == "click":
            await target.click()
        elif kind == "hover":
            await target.hover()
        elif kind == "navigate":
            await page.goto(value, wait_until="domcontentloaded")
        elif kind == "select":
            await target.select_option(value)
        elif kind == "fill":
            await target.fill(value)
        elif kind == "check":
            await target.set_checked(value)
        elif kind == "scroll":
            await target.evaluate(
                "(el,step)=>el.scrollBy({[step.axis==='y'?'top':'left']:step.amount,behavior:'instant'})",
                value,
            )
        await branch.settle()

    async def bootstrap(self, branch, *, replay=False):
        access = self.discovery.transport.access_gate(self.request.url)
        if access:
            raise LimitReached("access:" + access)
        if branch.targets:
            branch.targets.activate("root", branch.active)
        await branch.page.goto(self.request.url, wait_until="domcontentloaded")
        for index, step in enumerate(self.request.actions):
            self.check_budget()
            branch.active = {
                "action_id": f"bootstrap:{index}",
                "phase": "bootstrap_replay" if replay else "bootstrap",
            }
            if branch.targets:
                branch.targets.activate("root", branch.active)
            target = branch.page.locator(step.selector) if step.selector else None
            self.actions_executed += 1
            self.replay_steps += int(replay)
            if step.kind in ("click", "fill", "select", "wait_for") and target is None:
                raise ValueError("Bootstrap action requires a selector")
            if step.kind == "click":
                await target.click()
            elif step.kind == "fill":
                purpose = await target.evaluate("el=>[el.type,el.name,el.id].join(' ')")
                if SECRET.search(purpose) or purpose.startswith("file "):
                    raise ValueError("Credential/file bootstrap needs a session adapter")
                await target.fill(step.value)
            elif step.kind == "select":
                await target.select_option(step.value)
            elif step.kind == "wait_for":
                await target.wait_for()
            elif step.kind == "press":
                if target:
                    await target.press(step.value)
                else:
                    await branch.page.keyboard.press(step.value)
            elif step.kind == "scroll":
                await branch.page.mouse.wheel(0, int(step.value or 800))
        await branch.settle()
        branch.active = {"action_id": "", "phase": "navigation"}

    async def walk(self, browser):
        async with self.branch_class(self, browser) as branch:
            await self.bootstrap(branch)
            root = await self.snapshot(branch)
            self.register(root, [])
        while self.frontier:
            self.check_budget()
            if len(self.states) >= self.request.max_states:
                raise LimitReached("state_budget")
            _, _, parent, path = heappop(self.frontier)
            action = path[-1]
            transition = {
                "action_id": action["id"],
                "from_state": parent,
                "to_state": None,
                "status": "pending",
            }
            self.transitions.append(transition)
            try:
                async with self.branch_class(self, browser) as branch:
                    await self.bootstrap(branch, replay=True)
                    current = await self.snapshot(branch)
                    for index, step in enumerate(path):
                        if current["id"] != step["parent_state"]:
                            raise ValueError("replay_state_changed")
                        await self.perform(branch, step, replay=index < len(path) - 1)
                        current = await self.snapshot(branch)
                    transition.update(to_state=current["id"], status="observed")
                    self.register(current, path)
                    self.discovery.graph.link(
                        self.action_nodes[action["id"]],
                        self.states[current["id"]]["node_id"],
                        "leads_to_state",
                    )
            except LimitReached:
                transition["status"] = "budget_exhausted"
                raise
            except Exception as exc:
                transition.update(
                    status="failed", reason=str(exc) if isinstance(exc, ValueError) else type(exc).__name__
                )
                self.defer(action["id"], transition["reason"], state_id=parent)

    def save(self):
        return _save_report(self)

    async def run(self):
        self.output.mkdir(parents=True, exist_ok=True, mode=0o700)
        if any(self.output.iterdir()):
            raise ValueError("Choose an empty exploration output directory")
        try:
            async with asyncio.timeout(self.request.max_seconds):
                async with self.runtime as runtime:
                    self.discovery.transport.engines.add(runtime.selected)
                    await self.walk(runtime.browser)
                if self.request.static_discovery:
                    for seed in self.request.seed_urls:
                        self.discovery.enqueue(seed)
                    await self.discovery.drain()
        except (LimitReached, TimeoutError) as exc:
            self.defer("", str(exc) if isinstance(exc, LimitReached) else "run_time_budget")
        except Exception as exc:
            self.defer("", "browser_failure:" + type(exc).__name__)
        finally:
            await self.discovery.transport.close()
        return self.save()


async def explore(request: ExploreRequest, output: Path, *, har: Path | None = None, initial_access=None):
    from .explore_durable import DurableExplorer

    explorer = DurableExplorer(request, output, har=har, initial_access=initial_access)
    try:
        return await explorer.run()
    finally:
        await explorer.discovery.transport.close()
