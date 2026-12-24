"""
Cost envelope + budgets — know what a harvest actually costs.
============================================================
"World-class" isn't only "did it work" — it's "how many records per dollar and
per browser-second." This module is a lightweight, ambient meter that primitives
record into and callers read off the result, without changing any signatures.

    from abom81 import cost
    with cost.measure() as m:
        ... run fetch / harvest / stealth ...
    result["cost"] = m.envelope()

Primitives (`fetch.smart_fetch`, `stealth`, `solvers`) call `cost.current().add_*`
into whatever meter is active on the context. When none is active, `current()`
returns a shared no-op meter so those calls are always safe and free.

Budgets are opt-in via env — `ABOM81_MAX_BROWSER_SEC`, `ABOM81_MAX_SOLVER_USD`.
When a running total crosses a budget, `guard()` raises `BudgetExceeded`, which
carries a structured error so the caller stops cleanly instead of burning spend.
Deterministic. No LLM.
"""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Optional

from abom81 import errors

_CURRENT: ContextVar[Optional["CostMeter"]] = ContextVar("abom81_cost_meter", default=None)


def _env_float(name: str) -> Optional[float]:
    v = os.getenv(name, "").strip()
    if not v:
        return None
    try:
        return float(v)
    except ValueError:
        return None


class BudgetExceeded(Exception):
    """Raised when a running cost total crosses a configured budget."""

    def __init__(self, detail: str, **ctx):
        self.detail = detail
        self.ctx = ctx
        super().__init__(detail)

    def as_error(self) -> dict:
        # 'config' = the caller set a budget and we hit it; carry a hint so the
        # agent knows to raise the budget or narrow the job rather than retry.
        return errors.error("config", self.detail, budget_exceeded=True,
                            hint="Raise ABOM81_MAX_* or reduce max_records/pages.", **self.ctx)


class CostMeter:
    """Accumulates the resources a run spent. Cheap; just counters."""

    __slots__ = ("browser_sec", "http_requests", "proxy_bytes", "solver_calls",
                 "solver_usd", "notes", "max_browser_sec", "max_solver_usd", "_lock")

    def __init__(self):
        self.browser_sec = 0.0
        self.http_requests = 0
        self.proxy_bytes = 0
        self.solver_calls = 0
        self.solver_usd = 0.0
        self.notes: list[str] = []
        self.max_browser_sec = _env_float("ABOM81_MAX_BROWSER_SEC")
        self.max_solver_usd = _env_float("ABOM81_MAX_SOLVER_USD")
        # Concurrent crawl / parallel Socrata fan-out record into one meter from
        # many threads (asyncio.to_thread copies the context, sharing this object),
        # so the counter updates must be atomic or increments are lost under load.
        self._lock = threading.Lock()

    # -- record ------------------------------------------------------------
    def add_http(self, n: int = 1):
        with self._lock:
            self.http_requests += int(n)

    def add_browser_sec(self, sec: float):
        if sec and sec > 0:
            with self._lock:
                self.browser_sec += float(sec)
            self.guard()

    def add_proxy_bytes(self, nbytes: int):
        if nbytes and nbytes > 0:
            with self._lock:
                self.proxy_bytes += int(nbytes)

    def add_solver(self, usd: float = 0.0, n: int = 1):
        with self._lock:
            self.solver_calls += int(n)
            self.solver_usd += float(usd or 0.0)
        self.guard()

    def note(self, msg: str):
        if msg:
            with self._lock:
                self.notes.append(str(msg)[:120])

    # -- budgets -----------------------------------------------------------
    def over_budget(self) -> str:
        if self.max_browser_sec is not None and self.browser_sec > self.max_browser_sec:
            return (f"browser budget exceeded: {self.browser_sec:.1f}s > "
                    f"{self.max_browser_sec:.1f}s")
        if self.max_solver_usd is not None and self.solver_usd > self.max_solver_usd:
            return (f"solver budget exceeded: ${self.solver_usd:.4f} > "
                    f"${self.max_solver_usd:.4f}")
        return ""

    def guard(self):
        """Raise BudgetExceeded if a budget is set and crossed."""
        reason = self.over_budget()
        if reason:
            raise BudgetExceeded(reason, browser_sec=round(self.browser_sec, 2),
                                 solver_usd=round(self.solver_usd, 4))

    # -- report ------------------------------------------------------------
    def envelope(self) -> dict:
        env = {"browser_sec": round(self.browser_sec, 2),
               "http_requests": self.http_requests,
               "solver_calls": self.solver_calls}
        if self.proxy_bytes:
            env["proxy_gb"] = round(self.proxy_bytes / 1e9, 6)
        if self.solver_usd:
            env["solver_usd"] = round(self.solver_usd, 4)
        if self.notes:
            env["notes"] = self.notes[:8]
        limits = {}
        if self.max_browser_sec is not None:
            limits["max_browser_sec"] = self.max_browser_sec
        if self.max_solver_usd is not None:
            limits["max_solver_usd"] = self.max_solver_usd
        if limits:
            env["budgets"] = limits
        return env


class _NoOp(CostMeter):
    """Active when no measurement is open — records nothing, never budgets."""
    def add_http(self, n: int = 1): pass
    def add_browser_sec(self, sec: float): pass
    def add_proxy_bytes(self, nbytes: int): pass
    def add_solver(self, usd: float = 0.0, n: int = 1): pass
    def note(self, msg: str): pass
    def guard(self): pass


_NOOP = _NoOp()


def current() -> CostMeter:
    """The meter active on this context, or a shared no-op (always safe)."""
    return _CURRENT.get() or _NOOP


@contextmanager
def measure():
    """Open a cost measurement for the duration of the block (sync or async —
    contextvars propagate into awaited coroutines). Yields the CostMeter."""
    m = CostMeter()
    token = _CURRENT.set(m)
    try:
        yield m
    finally:
        _CURRENT.reset(token)


@contextmanager
def browser_span():
    """Time a browser-tier operation and add the elapsed seconds to the active
    meter (which may budget-trip). Use around a real-browser fetch/render."""
    t0 = time.time()
    try:
        yield
    finally:
        current().add_browser_sec(time.time() - t0)
