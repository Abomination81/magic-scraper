"""Durable deadlines for failed native download branches, never inline CDP retries."""

import asyncio
import time

from .native_download_spec import retry_deadline


def clear_manual_holds(states):
    # Explicit retry_failed may clear an indeterminate header hold, not a known deadline.
    return {
        host: {k: v for k, v in state.items() if k != "native_retry_hold"} for host, state in states.items()
    }


class NativeRetries:
    def __init__(self, explorer):
        self.e = explorer
        self.waited = 0.0
        self.failed_this_run = set()

    async def ready(self, key):
        from .explore import LimitReached

        options = self.e.request.native_downloads
        if options is None:
            return
        row = self.e.native_retries.get(key)
        if row and row["status"] != "succeeded":
            if row["attempts"] >= options.max_attempts:
                raise LimitReached("native_retry_attempt_budget")
            renewed = getattr(self.e, "renewal", None) and self.e.renewal.allowed(key)
            if (
                row["status"] == "failed"
                and not renewed
                and (not self.e.request.retry_failed or key in self.failed_this_run)
            ):
                raise LimitReached("native_retry_requires_repair")
        states = self.e.discovery.transport.access.states.values()
        if any(s.get("native_retry_hold") for s in states):
            raise LimitReached("native_retry_manual_hold")
        deadline = max(
            [row.get("not_before", 0) or 0] if row else [0],
        )
        # Replaying a branch can revisit several origins. Conservatively preserve all cooldowns.
        deadline = max(deadline, *(s.get("retry_at", 0) for s in states), 0)
        delay = max(0, deadline - time.time())
        if delay > max(0, options.max_wait_seconds - self.waited):
            raise LimitReached("native_retry_wait")
        if delay:
            started = time.monotonic()
            await asyncio.sleep(delay)
            self.waited += time.monotonic() - started
        self.e.check_budget()

    def failed(self, key, exc):
        self.failed_this_run.add(key)
        previous = self.e.native_retries.get(key, {})
        attempts = previous.get("attempts", 0) + 1
        evidence = exc.evidence
        now = time.time()
        not_before = None
        if evidence["retryable"]:
            backoff, _ = retry_deadline({}, attempts, now=now)
            not_before = max(backoff, evidence.get("retry_at") or 0)
        history = [
            *previous.get("history", []),
            dict(
                at=now,
                reason=evidence["reason"],
                response_ids=evidence["response_ids"],
                retryable=evidence["retryable"],
                not_before=not_before,
            ),
        ]
        row = dict(
            key=key,
            attempts=attempts,
            status="pending" if evidence["retryable"] else "failed",
            not_before=not_before,
            history=history,
        )
        self.e.native_retries[key] = row
        return row

    def succeeded(self, key):
        if key in self.e.native_retries:
            self.e.native_retries[key].update(status="succeeded", not_before=None)
