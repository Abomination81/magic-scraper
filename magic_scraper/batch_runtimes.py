"""Exclusive Chromium runtimes for one batch, bounded by the batch's worker semaphore."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from .browser_runtime import BrowserRuntime


def _clean(runtime: BrowserRuntime) -> bool:
    try:
        browser = runtime.browser
        return browser is not None and browser.is_connected() and not browser.contexts
    except Exception:
        # A broken connection may also prevent inspecting its contexts.
        return False


async def _dispose(*runtimes: BrowserRuntime) -> None:
    if not runtimes:
        return
    # Start every shutdown before waiting. Cancellation must not interrupt driver teardown.
    cleanup = asyncio.gather(
        *(runtime.__aexit__(None, None, None) for runtime in runtimes), return_exceptions=True
    )
    try:
        outcomes = await asyncio.shield(cleanup)
    except asyncio.CancelledError:
        await cleanup
        raise
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome


class BatchRuntimes:
    """Only idle runtimes are shared. Each job owns its runtime until the result is known."""

    def __init__(self) -> None:
        self._idle: list[BrowserRuntime] = []
        self._closed = False

    @property
    def idle(self) -> tuple[BrowserRuntime, ...]:
        return tuple(self._idle)

    async def _acquire(self, mode: str) -> BrowserRuntime:
        if mode != "chromium":
            raise ValueError("Only forced Chromium is eligible")
        while self._idle:
            runtime = self._idle.pop()
            if _clean(runtime):
                return runtime
            await _dispose(runtime)
        if self._closed:
            raise RuntimeError("Batch runtimes are closed")
        runtime = await BrowserRuntime(mode).__aenter__()
        if not _clean(runtime):
            await _dispose(runtime)
            raise RuntimeError("Chromium did not start with a clean browser")
        return runtime

    @asynccontextmanager
    async def job(self) -> AsyncIterator[BrowserJob]:
        job = BrowserJob(self)
        reuse = False
        try:
            yield job
            reuse = job.reusable
        finally:
            runtime = job.runtime
            if runtime is not None:
                if reuse and not self._closed and _clean(runtime):
                    self._idle.append(runtime)
                else:
                    await _dispose(runtime)

    @asynccontextmanager
    async def lease(self, mode: str) -> AsyncIterator[BrowserRuntime]:
        """For jobs whose success is known at context exit."""
        async with self.job() as job, job.lease(mode) as runtime:
            yield runtime
            job.reusable = True

    async def close(self) -> None:
        self._closed = True
        idle, self._idle = self._idle, []
        await _dispose(*idle)


class BrowserJob:
    def __init__(self, pool: BatchRuntimes) -> None:
        self._pool = pool
        self.runtime: BrowserRuntime | None = None
        self.reusable = False

    @asynccontextmanager
    async def lease(self, mode: str) -> AsyncIterator[BrowserRuntime]:
        # Start lazily, inside the page reader's timeout and startup error handling.
        if self.runtime is not None:
            raise RuntimeError("A batch job may only lease one runtime")
        self.runtime = await self._pool._acquire(mode)
        yield self.runtime
