"""Explain access failures and keep bounded, per-origin cooldown/repair state."""

from __future__ import annotations

import time
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from .urls import origin

REPAIR = {"authentication_required", "forbidden", "challenge"}


class AccessController:
    def __init__(self, saved=None):
        self.states = dict(saved or {})
        self.events = []

    def gate(self, url, operation=""):
        state = self.states.get(origin(url), {})
        if state.get("native_retry_hold"):
            return "rate_limited"
        if state.get("retry_at", 0) > time.time():
            return "rate_limited"
        failure = state.get("operations", {}).get(operation, {})
        if failure.get("kind") in REPAIR:
            return failure["kind"]
        if operation and operation in state.get("verified_operations", []):
            return ""
        route = state.get("routes", {}).get(urlsplit(url).path or "/", {})
        if route.get("kind") in REPAIR:
            return route["kind"]
        kind = state.get("kind", "")
        if kind in REPAIR:
            return kind
        if state.get("retry_at", 0) > time.time():
            return "rate_limited"
        return ""

    def verify(self, url, operation):
        host = origin(url)
        state = dict(self.states.get(host, {}))
        failures = dict(state.get("operations", {}))
        failures.pop(operation, None)
        state["operations"] = failures
        verified = list(state.get("verified_operations", []))
        if operation not in verified:
            verified.append(operation)
        state["verified_operations"] = verified[-2000:]
        self.states[host] = state

    def observe(self, url, kind, headers=None, operation=""):
        host = origin(url)
        previous = self.states.get(host, {})
        routes = dict(previous.get("routes", {}))
        if operation and kind in REPAIR:
            failures = dict(previous.get("operations", {}))
            if operation in failures or len(failures) < 2000:
                failures[operation] = {
                    "kind": kind,
                    "at": time.time(),
                    "next_action": "repair_profile_or_access",
                }
            state = {**previous, "operations": failures}
        elif kind in {"authentication_required", "forbidden"}:
            if len(routes) < 500:
                routes[urlsplit(url).path or "/"] = {
                    "kind": kind,
                    "next_action": "repair_profile_or_access",
                    "at": time.time(),
                }
            state = {**previous, "routes": routes}
        elif kind == "challenge":
            state = {
                **previous,
                "kind": kind,
                "next_action": "repair_profile_or_access",
                "at": time.time(),
                "routes": routes,
            }
        elif kind == "rate_limited":
            raw = (headers or {}).get("retry-after", "")
            try:
                until = time.time() + float(raw) if raw.isdigit() else parsedate_to_datetime(raw).timestamp()
            except (ValueError, TypeError, OverflowError):
                until = time.time() + 1
            state = {
                **previous,
                # A cooldown expires independently of an unresolved access hold.
                **(
                    {}
                    if previous.get("kind") in REPAIR
                    else {"kind": kind, "next_action": "wait_for_cooldown"}
                ),
                # A shorter cooldown from an overlapping response cannot cancel the first.
                "retry_at": max(time.time(), until, previous.get("retry_at", 0)),
                "routes": routes,
            }
        elif kind == "accessible":
            # A public asset does not establish that the protected API works again.
            if previous.get("kind") in REPAIR:
                return
            if (
                routes
                or previous.get("operations")
                or previous.get("verified_operations")
                or previous.get("retry_at", 0) > time.time()
                or previous.get("native_retry_hold")
            ):
                self.states[host] = previous
            else:
                self.states.pop(host, None)
            return
        else:
            return
        self.states[host] = state
        if len(self.events) < 200:
            self.events.append({"origin": host, "kind": kind, "route": urlsplit(url).path or "/"})

    def report(self):
        return {"origin_states": self.states, "events": self.events}
