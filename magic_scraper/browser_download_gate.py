"""Admit Chromium native downloads and ordinary redirect hops.

Playwright routes requests with a networkId. Browser-level Fetch also exposes
native anchor downloads without that ID; route those through the same policy.
Playwright also auto-continues redirects without invoking its context route;
the explicit redirectedRequestId transfers admission of those hops here.
The runtime owns an isolated browser, with one active exploration context.
"""

import asyncio
from types import SimpleNamespace


class NativeRequest:
    def __init__(self, event):
        value = event["request"]
        self.url, self.method = value["url"], value["method"]
        self.post_data, self.headers = value.get("postData"), value.get("headers", {})
        self.resource_type = "download"
        self.owner = None
        self.native_frame_id = event.get("frameId", "")
        self.native_network_id = event.get("networkId", "")

    @property
    def frame(self):
        if self.owner is None:
            raise ValueError("Native download frame is not yet associated")
        return SimpleNamespace(page=self.owner, parent_frame=None)

    def is_navigation_request(self):
        return False


class NativeRoute:
    def __init__(self, session, event):
        self.session, self.event = session, event
        self.request = NativeRequest(event)
        self.done = False

    async def continue_(self):
        await self.session.send("Fetch.continueRequest", {"requestId": self.event["requestId"]})
        self.done = True

    async def abort(self):
        await self.session.send(
            "Fetch.failRequest", {"requestId": self.event["requestId"], "errorReason": "BlockedByClient"}
        )
        self.done = True


class DownloadGate:
    def __init__(
        self,
        browser,
        handle,
        response=None,
        *,
        max_pending=None,
        overflow=None,
        observe=None,
        admit_all=False,
    ):
        self.browser, self.handle = browser, handle
        self.response, self.max_pending, self.overflow = response, max_pending, overflow
        self.observe = observe
        self.admit_all = admit_all
        self.session = None
        self.tasks, self.errors = set(), []

    async def start(self):
        self.session = await self.browser.new_browser_cdp_session()
        try:
            self.session.on("Fetch.requestPaused", self.created)
            await self.session.send(
                "Fetch.enable",
                {
                    "patterns": [
                        {"urlPattern": "*", "requestStage": stage}
                        for stage in (["Request", "Response"] if self.response else ["Request"])
                    ]
                },
            )
        except BaseException:
            await self.close()
            raise
        return self

    def created(self, event):
        if self.max_pending is not None and len(self.tasks) >= self.max_pending:
            # Closing the isolated context cancels paused requests without releasing them to the network.
            if self.overflow is not None:
                callback, self.overflow = self.overflow, None
                task = asyncio.create_task(callback())
                self.tasks.add(task)
                task.add_done_callback(self.finished)
            return
        task = asyncio.create_task(self.process(event))
        self.tasks.add(task)
        task.add_done_callback(self.finished)

    def finished(self, task):
        if task not in self.tasks:
            return
        self.tasks.discard(task)
        if not task.cancelled() and task.exception() is not None and not self.errors:
            self.errors.append(task.exception())

    async def process(self, event):
        route = NativeRoute(self.session, event)
        if self.admit_all and event.get("networkId"):
            route.request.resource_type = event.get("resourceType", "Other").lower()
            route.request.native_admission = True
        try:
            if self.observe and "responseStatusCode" not in event and "responseErrorReason" not in event:
                await self.observe(event)
            if "responseStatusCode" in event or "responseErrorReason" in event:
                if self.response:
                    await self.response(event)
                await route.continue_()
            elif not self.admit_all and event.get("networkId") and not event.get("redirectedRequestId"):
                await route.continue_()  # The normal context route owns this request.
            else:
                await self.handle(route)
        finally:
            if not route.done:
                try:
                    await route.abort()
                except Exception:
                    pass  # Closing the owning context also cancels its request.

    async def wait(self):
        while self.tasks:
            pending = list(self.tasks)
            await asyncio.gather(*pending, return_exceptions=True)
            # gather can return synchronously for already-finished tasks before
            # their scheduled callbacks run. Drain them explicitly, once.
            for task in pending:
                self.finished(task)
        if self.errors:
            raise self.errors[0]

    async def close(self):
        # Called after the exploration context is closed, never while it can send traffic.
        for task in list(self.tasks):
            task.cancel()
        if self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)
        if self.session:
            try:
                await self.session.detach()
            finally:
                self.session = None


async def native_owner(context, frame_id, owners=None):
    """Associate using actual CDP frame IDs, never URL or event order."""

    owners = {} if owners is None else owners
    if frame_id in owners and not owners[frame_id].is_closed():
        return owners[frame_id]

    def remember(tree, page):
        owners[tree["frame"]["id"]] = page
        for child in tree.get("childFrames", []):
            remember(child, page)

    for page in context.pages:
        session = None
        try:
            async with asyncio.timeout(1):
                session = await context.new_cdp_session(page)
                tree = await session.send("Page.getFrameTree")
            remember(tree["frameTree"], page)
            if frame_id in owners:
                return page
        except Exception:
            continue
        finally:
            if session:
                try:
                    await asyncio.wait_for(session.detach(), 1)
                except Exception:
                    pass
    return None
