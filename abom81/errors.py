"""
Structured errors — say WHY something failed, not just that it returned nothing.
================================================================================
A scraper that returns `[]` on failure is indistinguishable from a site that has
no data. This module gives every path one vocabulary for failure so the driving
AI can react correctly (retry vs escalate vs give up vs fix config):

    kind          meaning                                     right reaction
    ───────       ──────────────────────────────────────     ─────────────────
    network       DNS/connection/TLS failure                  retry / check URL
    timeout       server too slow                             retry / raise timeout
    blocked       anti-bot / 403 / challenge page             escalate stealth tier
    rate_limited  429 / 503 / throttle                        back off, slow down
    not_found     404 / empty resource                        wrong URL / gone
    parse         response wasn't the shape we expected        wrong endpoint/format
    empty         valid response, zero records                 filters too narrow
    unsupported   we don't handle this case                    different strategy
    dependency    an optional engine/model isn't installed     install the extra
    config        caller passed something invalid              fix the arguments

Convention: fallible tools return a dict. On failure it carries
`{"ok": False, "error": {"kind","detail",...}}`; on success `{"ok": True, ...}`.
Helpers below build those consistently. Deterministic. No LLM.
"""

from __future__ import annotations

KINDS = ("network", "timeout", "blocked", "rate_limited", "not_found",
         "parse", "empty", "unsupported", "dependency", "config", "unknown")


class ScrapeError(Exception):
    """An error with a machine-readable `kind` and free-text `detail`."""

    def __init__(self, kind: str, detail: str = "", **ctx):
        self.kind = kind if kind in KINDS else "unknown"
        self.detail = detail
        self.ctx = ctx
        super().__init__(f"[{self.kind}] {detail}")

    def as_error(self) -> dict:
        return error(self.kind, self.detail, **self.ctx)


def error(kind: str, detail: str = "", **ctx) -> dict:
    """Build a failure result: {"ok": False, "error": {kind, detail, ...ctx}}."""
    e = {"kind": kind if kind in KINDS else "unknown", "detail": str(detail)[:500]}
    e.update({k: v for k, v in ctx.items() if v is not None})
    return {"ok": False, "error": e}


def ok(**data) -> dict:
    """Build a success result: {"ok": True, ...data}."""
    return {"ok": True, **data}


def classify(exc: Exception) -> tuple[str, str]:
    """Map a raised exception to (kind, detail) without importing httpx eagerly."""
    name = type(exc).__name__
    msg = str(exc)[:300]
    low = (name + " " + msg).lower()
    if "timeout" in low:
        return "timeout", msg or name
    if any(s in low for s in ("connect", "dns", "resolve", "ssl", "tls",
                              "connection", "network", "socket", "getaddrinfo")):
        return "network", msg or name
    if any(s in low for s in ("json", "decode", "parse", "expecting value",
                              "unmarshal", "not valid")):
        return "parse", msg or name
    if isinstance(exc, (ModuleNotFoundError, ImportError)):
        return "dependency", msg or name
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        return "config", msg or name
    return "unknown", msg or name


def from_exception(exc: Exception, **ctx) -> dict:
    """Turn any exception into a structured failure result."""
    kind, detail = classify(exc)
    return error(kind, ctx.pop("detail", detail), exc_type=type(exc).__name__, **ctx)


def from_status(status: int, url: str = "") -> dict | None:
    """Structured error for an HTTP status, or None if the status is fine (<400)."""
    if status is None:
        return error("network", "no response", url=url)
    if status < 400:
        return None
    if status in (401, 403):
        return error("blocked", f"HTTP {status}", status=status, url=url)
    if status == 404:
        return error("not_found", "HTTP 404", status=status, url=url)
    if status in (429, 503):
        return error("rate_limited", f"HTTP {status}", status=status, url=url)
    return error("network", f"HTTP {status}", status=status, url=url)
