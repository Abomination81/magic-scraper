"""Deny unsupported worker constructors and stop observed native worker targets.

Playwright's page WebSocket routing does not cover worker constructors. The
isolated browser owns these CDP sessions. Other clients can resume native targets,
so the constructor guard is also required before author scripts execute.
"""

import asyncio
import json
from uuid import uuid4


FILTER = [{"type": "worker"}, {"type": "shared_worker"}, {"type": "service_worker"}, {"exclude": True}]


class WorkerPolicy:
    def __init__(self, context, browser):
        self.context, self.browser = context, browser
        self.sessions, self.tasks, self.pending = [], set(), {}
        self._page_sessions = {}
        self.notice = lambda url: None
        self.seen = set()
        self.closed = False
        self.related = set()
        self.related_session = None
        self.close_lock = asyncio.Lock()

    def attached(self, event):
        info = event["targetInfo"]
        if info["type"] not in {"worker", "shared_worker", "service_worker"}:
            return
        if info["targetId"] in self.seen:
            return
        self.seen.add(info["targetId"])
        self.notice(info.get("url", ""))
        # Paused-before-start is the policy boundary, including when target closure
        # is unsupported. Never issue Runtime.runIfWaitingForDebugger to a worker.
        if not event.get("waitingForDebugger") or len(self.seen) > 100:
            task = asyncio.create_task(self.context.close())
        else:
            task = asyncio.create_task(self.destroy(info["targetId"]))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def destroy(self, target):
        try:
            await self.sessions[0].send("Target.closeTarget", {"targetId": target})
        except Exception:
            pass  # Target remains paused; context closure releases it.

    async def start(self):
        # Another CDP client (including Playwright) can resume a shared worker.
        # Block unsupported constructors before author scripts as well as holding
        # native worker targets. Never rely on a paused-target notification alone.
        binding = "__magicWorkerDenied_" + uuid4().hex

        def blocked(source, url):
            self.notice(str(url)[:8000])

        await self.context.expose_binding(binding, blocked)
        await self.context.add_init_script(
            """(() => {
          const report = globalThis["""
            + json.dumps(binding)
            + """];
          let notices = 0;
          for (const name of ['Worker', 'SharedWorker']) {
            if (!(name in globalThis)) continue;
            Object.defineProperty(globalThis, name, {configurable:false, writable:false,
              value: function(url) {
                try { if (++notices <= 100) report(String(new URL(String(url), location.href))).catch(() => {}); } catch (_) {}
                throw new DOMException('Worker networking is unavailable under this capture policy', 'SecurityError');
              }
            });
          }
        })()"""
        )
        session = await self.browser.new_browser_cdp_session()
        self.sessions.append(session)
        session.on("Target.attachedToTarget", self.attached)
        await session.send(
            "Target.setAutoAttach",
            {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True, "filter": FILTER},
        )
        # autoAttachRelated replaces setAutoAttach on its session. Keep a separate
        # browser session so shared-worker admission remains active globally.
        self.related_session = await self.browser.new_browser_cdp_session()
        self.sessions.append(self.related_session)
        self.related_session.on("Target.attachedToTarget", self.attached)
        self.context.on("page", self.created)
        self.context.on("close", self.close)
        return self

    def created(self, page):
        if not self.closed and page not in self.pending and not page.is_closed():
            self.pending[page] = asyncio.create_task(self.attach(page))
            page.once("close", self._page_closed)

    def _page_closed(self, page):
        task = self.pending.get(page)
        if task is None:
            return
        if not task.done():
            # Let in-flight CDP calls settle before dropping their session and target.
            task.add_done_callback(lambda _: self._page_closed(page))
            return
        del self.pending[page]
        if not task.cancelled():
            task.exception()  # A popup can close before anyone awaits its attachment.
        if page in self._page_sessions:
            # Chromium closes the page session with its target. Both browser sessions stay live.
            session, target = self._page_sessions.pop(page)
            self.sessions.remove(session)
            self.related.discard(target)

    async def ensure(self, page):
        if self.closed or page.is_closed():
            raise RuntimeError("Cannot attach worker policy to a closed page or context")
        self.created(page)
        await self.pending[page]

    async def attach(self, page):
        session = await self.context.new_cdp_session(page)
        self.sessions.append(session)
        self._page_sessions[page] = session, None
        session.on("Target.attachedToTarget", self.attached)
        await session.send(
            "Target.setAutoAttach",
            {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True, "filter": FILTER},
        )
        info = await session.send("Target.getTargetInfo")
        target = info["targetInfo"]["targetId"]
        self._page_sessions[page] = session, target
        await self.related_target(target)

    async def related_target(self, target):
        if target not in self.related:
            await self.related_session.send(
                "Target.autoAttachRelated",
                {"targetId": target, "waitForDebuggerOnStart": True, "filter": FILTER},
            )
            self.related.add(target)

    async def ensure_targets(self):
        # A popup's native target exists before its first HTTP navigation obtains
        # a Playwright Page. Govern every actual page/frame target in this isolated
        # browser; never infer request ownership from a URL or event order.
        result = await self.sessions[0].send("Target.getTargets")
        for info in result["targetInfos"]:
            if info["type"] in {"page", "iframe"}:
                await self.related_target(info["targetId"])

    async def close(self, *_):
        async with self.close_lock:
            await self.finish_close()

    async def finish_close(self):
        if self.closed:
            return
        self.closed = True
        self.context.remove_listener("page", self.created)
        for task in self.pending.values():
            if not task.done():
                task.cancel()
        if self.pending:
            await asyncio.gather(*self.pending.values(), return_exceptions=True)
        if self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)
        for session in list(self.sessions):
            try:
                await session.detach()
            except Exception:
                pass
        self.pending.clear()
        self._page_sessions.clear()
        self.related.clear()
        self.sessions.clear()


async def install(context, browser):
    if hasattr(context, "_magic_workers"):
        return context._magic_workers
    policy = WorkerPolicy(context, browser)
    try:
        await policy.start()
    except BaseException:
        await policy.close()
        raise
    context._magic_workers = policy
    return policy


async def new_page(context):
    page = await context.new_page()
    if hasattr(context, "_magic_workers"):
        await context._magic_workers.ensure(page)
    return page
