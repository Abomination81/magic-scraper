"""Bounded browser targets with stable creation provenance and target-local replay."""

import asyncio
from dataclasses import dataclass, field

from .recipes import canonical
from .urls import digest, safe_url


@dataclass
class Target:
    page: object
    creator: object = None
    opener: object = None
    birth: dict = field(default_factory=dict)
    active: dict = field(default_factory=dict)
    first_url: str = ""
    name: str | None = None
    id: str = ""
    records: list = field(default_factory=list)
    record_ids: set = field(default_factory=set)
    ready: bool = False


def identity(item):
    return digest(
        canonical([item["creator"], item["created_action"], item["name"], item["initial_url_hash"]])
    )


class BrowserTargets:
    def __init__(self, branch):
        self.branch = branch
        self.current = branch.page
        root = Target(branch.page, id="root", ready=True, name="", first_url=branch.e.request.url)
        self.pages = {branch.page: root}
        self.pending = set()
        self.error = ""
        branch.context.on("page", self.created)

    def spawn(self, coro):
        def finished(task):
            self.pending.discard(task)
            if not task.cancelled() and task.exception() is not None:
                self.error = "browser_target_lifecycle_failed"

        task = asyncio.create_task(coro)
        self.pending.add(task)
        task.add_done_callback(finished)
        return task

    def created(self, page):
        if page in self.pages:
            return self.pages[page]
        if len(self.pages) > self.branch.e.request.max_targets:
            self.spawn(page.close())
            return Target(page)
        creator = self.pages.get(self.current, self.pages[self.branch.page])
        target = Target(
            page, creator=creator, birth=dict(self.branch.active), active=dict(self.branch.active)
        )
        self.pages[page] = target
        page.set_default_timeout(self.branch.e.request.timeout * 1000)
        if len(self.pages) > self.branch.e.request.max_targets:
            self.branch.e.limit_reason = "browser_target_budget"
            self.spawn(page.close())
        else:
            self.spawn(self.resolve_opener(target))
        return target

    async def resolve_opener(self, target):
        try:
            opener = await target.page.opener()
            if opener:
                target.opener = self.pages.get(opener) or self.created(opener)
                target.creator = target.opener
                # Per-opener history distinguishes background opener work from actions in another window.
                target.birth = dict(target.opener.active or target.birth)
            target.ready = True
        except Exception:
            self.error = "browser_target_opener_unavailable"

    def request(self, request, record):
        try:
            page = request.frame.page
        except Exception:
            # Playwright may not expose the frame during an initial popup navigation.
            # Resolve it again after a response; never invent a page identity.
            record["target_pending"] = True
            return
        target = self.pages.get(page) or self.created(page)
        if not target.first_url and request.is_navigation_request() and not request.frame.parent_frame:
            if request.url.startswith(("http://", "https://")):
                target.first_url = request.url
        if id(record) not in target.record_ids:
            target.records.append(record)
            target.record_ids.add(id(record))
        record.pop("target_pending", None)
        record.setdefault("target_action_id", target.active.get("action_id", ""))
        if target.id:
            record["target_id"] = target.id

    def activate(self, target_id, action):
        target = next((t for t in self.pages.values() if t.id == target_id), None)
        if not target or target.page.is_closed():
            raise ValueError("replay_target_missing_or_closed")
        self.current = target.page
        target.active = dict(action)
        return target.page

    async def settle_age(self):
        if self.pending:
            return 0
        ages = []
        for target in list(self.pages.values()):
            if not target.page.is_closed():
                try:
                    ages.append(
                        await target.page.evaluate("performance.now()-(window.__magicLastMutation||0)")
                    )
                except Exception:
                    return 0
        return min(ages, default=self.branch.e.request.settle_ms)

    async def loading(self):
        # An aborted popup navigation can finish before Playwright exposes its page.
        # Keep it within the existing navigation budget until its frame is available.
        for request, record in self.branch.exchanges.items():
            if record.get("target_pending") and request.is_navigation_request():
                self.request(request, record)
                if record.get("target_pending"):
                    return True
        if self.pending:
            return True
        for target in list(self.pages.values()):
            if target.id == "root" or target.page.is_closed():
                continue
            try:
                if await target.page.evaluate(
                    "document.readyState==='loading'||(location.href==='about:blank' && !document.body?.textContent?.trim() && !document.body?.children.length)"
                ):
                    return True
            except Exception:
                return True
        return False

    async def descriptors(self):
        if self.pending:
            await asyncio.gather(*list(self.pending))
        # A popup's initial request may precede the page event even at response time.
        # Retry the browser's actual frame association after settling; never join by URL/order.
        for request, record in list(self.branch.exchanges.items()):
            if record.get("target_pending"):
                self.request(request, record)
        if self.branch.e.limit_reason:
            from .explore import LimitReached

            raise LimitReached(self.branch.e.limit_reason)
        if self.error:
            raise ValueError(self.error)
        unresolved = list(self.pages.values())
        descriptors = []
        seen = set()
        while unresolved:
            progress = False
            for target in list(unresolved):
                if not target.ready or target.creator and not target.creator.id:
                    continue
                page = target.page
                if target.name is None:
                    target.name = "" if page.is_closed() else await page.evaluate("String(window.name||'')")
                    if len(target.name) > 1000:
                        raise ValueError("browser_target_name_limit")
                if not target.first_url:
                    target.first_url = page.url or "about:blank"
                current = page.url or target.first_url
                item = dict(
                    creator=target.creator.id if target.creator else "",
                    opener=target.opener.id if target.opener else "",
                    created_action=target.birth.get("action_id", ""),
                    name=target.name,
                    initial_url=safe_url(target.first_url),
                    initial_url_hash=digest(target.first_url),
                    url=safe_url(current),
                    url_hash=digest(current),
                    status="closed" if page.is_closed() else "open",
                )
                if not target.id:
                    target.id = identity(item)
                if target.id in seen:
                    raise ValueError("browser_target_creation_ambiguous")
                seen.add(target.id)
                item["id"] = target.id
                if not page.is_closed():
                    eligible = current.startswith(
                        ("http://", "https://")
                    ) and self.branch.e.discovery.transport.in_scope(current)
                    inherited = current in {"about:blank", "about:srcdoc"} and bool(target.creator)
                    if inherited and not self.branch.native_admission:
                        explorer = self.branch.e
                        reason = "generated_document_network_capture_unavailable"
                        explorer.defer(target.birth.get("action_id", ""), reason, target_id=target.id)
                        explorer.discovery.capture_incomplete = True
                        if self.branch.events:
                            self.branch.events.notice(reason, explorer.request.url)
                    if not eligible and not inherited:
                        item["status"] = "excluded"
                        self.branch.e.defer(
                            target.birth.get("action_id", ""),
                            "target_out_of_scope_or_unavailable",
                            url=safe_url(current),
                            target_id=target.id,
                        )
                for record in target.records:
                    record["target_id"] = target.id
                descriptors.append(item)
                unresolved.remove(target)
                progress = True
            if not progress:
                raise ValueError("browser_target_creation_unresolved")
        return sorted(descriptors, key=lambda x: (x["id"] != "root", x["id"]))

    async def snapshot(self, explorer):
        from .explore import fingerprint

        targets = await self.descriptors()
        frames = []
        for item in targets:
            if item["status"] != "open":
                continue
            page = next(t.page for t in self.pages.values() if t.id == item["id"])
            remaining_frames = explorer.request.max_frames - len(frames)
            remaining_controls = explorer.request.max_controls - sum(len(f["controls"]) for f in frames)
            state = await explorer.snapshot_page(
                self.branch,
                page,
                target_id=item["id"],
                frame_budget=remaining_frames,
                control_budget=remaining_controls,
            )
            frames.extend(state["frames"])
        # A target created while inventorying changes the context; never silently omit it.
        if self.pending or len(targets) != len(self.pages):
            raise ValueError("browser_targets_changed_during_inventory")
        return dict(
            id=fingerprint(frames, targets),
            url=safe_url(self.branch.page.url),
            frames=frames,
            targets=targets,
        )

    async def close(self):
        for task in list(self.pending):
            task.cancel()
        if self.pending:
            await asyncio.gather(*list(self.pending), return_exceptions=True)


def validate_targets(state, actions):
    targets = state.get("targets")
    if targets is None:
        return
    fields = {
        "id",
        "creator",
        "opener",
        "created_action",
        "name",
        "initial_url",
        "initial_url_hash",
        "url",
        "url_hash",
        "status",
    }
    if not isinstance(targets, list) or any(
        not isinstance(t, dict) or set(t) != fields or any(not isinstance(v, str) for v in t.values())
        for t in targets
    ):
        raise ValueError("UI target schema corrupt")
    by_id = {t["id"]: t for t in targets}
    if len(by_id) != len(targets) or "root" not in by_id:
        raise ValueError("UI target inventory corrupt")
    for key, target in by_id.items():
        if (
            (key == "root" and (target["creator"] or target["opener"] or target["created_action"]))
            or (key != "root" and not target["creator"])
            or key != "root"
            and key != identity(target)
            or target["status"] not in {"open", "closed", "excluded"}
            or target["creator"]
            and target["creator"] not in by_id
            or target["opener"]
            and target["opener"] not in by_id
            or target["created_action"]
            and not target["created_action"].startswith("bootstrap:")
            and target["created_action"] not in actions
        ):
            raise ValueError("UI target creation provenance corrupt")
        seen = {key}
        parent = target["creator"]
        while parent:
            if parent not in by_id:
                raise ValueError("UI target creation provenance corrupt")
            if parent in seen:
                raise ValueError("UI target creator cycle")
            seen.add(parent)
            parent = by_id[parent]["creator"]
    for frame in state["frames"]:
        if frame.get("target_id") not in by_id or by_id[frame["target_id"]]["status"] != "open":
            raise ValueError("UI frame target corrupt")
        if any(c.get("target_id") != frame["target_id"] for c in frame["controls"]):
            raise ValueError("UI control target corrupt")
