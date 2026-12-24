"""Verified renewal between closed browser passes, under the existing UI lock."""

import copy
import time
import uuid

from .access import REPAIR
from .browser_repair_spec import (
    preparation_contract,
    probe_bindings,
    probe_contexts,
    export_context,
    repair_transport,
)
from .credentials import fingerprint, material_fingerprint
from .sessions import prepare_session

REASONS = {prefix + state for prefix in ("browser_download:", "native_download:") for state in REPAIR}


class BrowserRenewal:
    def __init__(self, explorer):
        self.e = explorer
        self.state = dict(
            version=1,
            contract=fingerprint(preparation_contract(explorer.request.session_repair)),
            targets={},
            attempts=[],
            grants={},
        )
        self.key, self.issues = "", []
        self.attempts_this_run = 0
        self.stop_reason = ""

    def context(self, request, record):
        if not request.url.startswith(("http://", "https://")):
            return
        try:
            binding = self.e.discovery.transport.operation_key(request.url, request.method, request.post_data)
            export = export_context(request.url, request.method, request.post_data)
        except ValueError:
            binding = export = ""
        record["renewal_context"] = dict(
            id=uuid.uuid4().hex,
            binding=binding,
            export=export,
        )

    def begin(self, key):
        self.key, self.issues = key, []

    def observe(self, kind, source_id, classification, records):
        contexts = sorted({r["renewal_context"]["id"] for r in records if r.get("renewal_context")})
        previous = next((i for i in self.issues if (i["kind"], i["source_id"]) == (kind, source_id)), None)
        if previous:
            previous["contexts"] = sorted(set(previous["contexts"]) | set(contexts))
            return
        self.issues.append(
            dict(kind=kind, source_id=source_id, classification=classification, contexts=contexts)
        )

    def finish(self, key, status, reason=""):
        if status == "budget_exhausted":
            self.key, self.issues = "", []
            return
        grant = self.state["grants"].pop(key, None)
        if grant:
            attempt = self.state["attempts"][grant["attempt"]]
            attempt.setdefault("replayed", {})[key] = status
        if status == "failed" and self.issues:
            issues = sorted(self.issues, key=lambda r: (r["kind"], r["source_id"]))
            value = dict(key=key, reason=reason, issues=issues)
            value["id"] = fingerprint(value)
            self.state["targets"][key] = value
        else:
            self.state["targets"].pop(key, None)
        self.key, self.issues = "", []

    def allowed(self, key):
        grant = self.state["grants"].get(key)
        target = self.state["targets"].get(key)
        return bool(grant and target and grant["target"] == target["id"])

    def contexts(self):
        return {
            r["renewal_context"]["id"]: r["renewal_context"]
            for r in self.e.network
            if r.get("renewal_context")
        }

    def selected(self):
        contexts = self.contexts()
        probes = probe_contexts(self.e.request, self.e.discovery.transport.profile)
        result = []
        for key, target in self.state["targets"].items():
            if self.allowed(key) or target["reason"] not in REASONS:
                continue
            if key != "root" and self.e.latest().get(key, {}).get("status") not in {
                "failed",
                "budget_exhausted",
            }:
                continue
            if any(i["classification"] not in REPAIR or not i["contexts"] for i in target["issues"]):
                continue
            if any(
                i["kind"] == "response" and self.e.native_responses[i["source_id"]].get("metadata_incomplete")
                for i in target["issues"]
            ):
                continue
            pairs = {
                (contexts[c]["binding"], contexts[c]["export"])
                for i in target["issues"]
                for c in i["contexts"]
                if c in contexts
            }
            if (
                not pairs
                or not pairs <= probes
                or any(c not in contexts for i in target["issues"] for c in i["contexts"])
            ):
                continue
            native = self.e.native_retries.get(key)
            if native and native["attempts"] >= self.e.request.native_downloads.max_attempts:
                continue
            result.append(
                dict(
                    key=key,
                    target=target["id"],
                    bindings=sorted({p[0] for p in pairs}),
                    evidence=copy.deepcopy(target),
                )
            )
        return sorted(result, key=lambda v: v["key"])

    def expired(self):
        return self.e.discovery.transport.profile.data["expires_at"] <= time.time()

    def verified(self, attempt, profile):
        evidence = profile.data.get("api_verification", {})
        if (
            evidence.get("renewal_id") != attempt["id"]
            or evidence.get("material_hash") != material_fingerprint(profile.data)
            or profile.data["id"] != attempt["profile_identity"]
            or profile.data["expires_at"] <= time.time()
        ):
            return None
        proven = {
            v.get("access_binding") for v in evidence.get("probes", []) if v.get("response_kind") == "file"
        }
        expected = {b for target in attempt["targets"] for b in target["bindings"]}
        if not expected <= proven:
            return None
        configured = {
            fingerprint(p.model_dump())
            for p in self.e.request.session_repair.probes
            if p.response_kind == "file"
        }
        if not configured <= {
            p.get("probe_id") for p in evidence.get("probes", []) if p.get("response_kind") == "file"
        }:
            return None
        from .access import AccessController

        access = AccessController(profile.data.get("access"))
        if any(
            access.gate(p["url"], p["access_binding"])
            for p in evidence.get("probes", [])
            if p.get("response_kind") == "file" and p.get("access_binding") in expected
        ):
            return None
        from .browser_repair_state import costs

        metrics = evidence.get("preparation_metrics")
        return metrics if costs(metrics) else None

    def grant(self, ordinal, attempt):
        for target in attempt["targets"]:
            if target["key"] == "profile":
                continue
            current = self.state["targets"].get(target["key"])
            if current is None or current["id"] != target["target"]:
                raise ValueError("Browser renewal failed target changed before replay")
            self.state["grants"][target["key"]] = dict(attempt=ordinal, target=current["id"])

    def restore(self):
        # A process may stop after profile promotion but before its UI receipt.
        # The promotion and exact preparation costs share one atomic profile write.
        profile = self.e.discovery.transport.profile
        for ordinal, attempt in enumerate(self.state["attempts"]):
            if attempt["status"] != "started":
                continue
            metrics = self.verified(attempt, profile)
            if metrics:
                for k in ("requests", "response_bytes"):
                    self.e.saved_totals[k] += metrics[k] - attempt["reserved"][k]
                attempt.update(
                    status="verified", metrics=metrics, revision=profile.data["revision"], recovered=True
                )
                self.grant(ordinal, attempt)
            else:
                attempt.update(status="interrupted", metrics=dict(attempt["reserved"]), estimated_cost=True)
        for key, grant in list(self.state["grants"].items()):
            if self.verified(self.state["attempts"][grant["attempt"]], profile) is None:
                self.state["grants"].pop(key)

    async def recover(self):
        e, request = self.e, self.e.request
        transport = e.discovery.transport
        expired = self.expired()
        targets = self.selected()
        if expired and (
            not e.root_id
            or e.frontier
            or self.state["targets"]
            or request.static_discovery
            and not e.static_done
        ):
            bindings = sorted(probe_bindings(request, transport.profile))
            targets = [dict(key="profile", target="", bindings=bindings)] + targets
        if not targets:
            self.stop_reason = "browser_renewal_no_matching_failure" if self.state["targets"] else ""
            return False
        if self.attempts_this_run >= request.max_session_repairs:
            self.stop_reason = "browser_renewal_run_attempt_budget"
            return False
        if len(self.state["attempts"]) >= request.max_session_repair_attempts:
            self.stop_reason = "browser_renewal_lifetime_attempt_budget"
            return False
        states = transport.access.states.values()
        if any(s.get("native_retry_hold") or s.get("retry_at", 0) > time.time() for s in states):
            self.stop_reason = "browser_renewal_cooldown"
            return False
        seconds = request.max_seconds - (time.monotonic() - e.started)
        remaining = request.max_requests - transport.requests
        byte_limit = request.max_total_bytes - transport.bytes
        if (
            seconds < 1
            or remaining < 1
            or byte_limit < 1024
            or e.branches_this_run >= request.max_branches_per_run
            or e.actions_executed >= request.max_actions
        ):
            self.stop_reason = "browser_renewal_shared_budget"
            return False
        preparation = request.session_repair
        candidate = preparation.model_copy(
            update=dict(
                max_seconds=min(preparation.max_seconds, seconds),
                max_requests=min(preparation.max_requests, remaining),
                max_total_bytes=min(preparation.max_total_bytes, byte_limit),
                max_response_bytes=min(preparation.max_response_bytes, request.max_response_bytes),
            )
        )
        # Closing the old transport releases its exclusive profile lease. No
        # browser context survives into this method; the UI lock stays held.
        await transport.close()
        attempt = dict(
            id=uuid.uuid4().hex,
            status="started",
            at=time.time(),
            targets=targets,
            profile_identity=transport.profile.data["id"],
            before_revision=transport.profile.data["revision"],
            reserved=dict(requests=candidate.max_requests, response_bytes=candidate.max_total_bytes),
        )
        self.state["attempts"].append(attempt)
        ordinal = len(self.state["attempts"]) - 1
        self.attempts_this_run += 1
        for k, attr in (("requests", "requests"), ("response_bytes", "bytes")):
            setattr(transport, attr, getattr(transport, attr) + attempt["reserved"][k])
        e.persist()  # A hard interruption retains a conservative cost reservation.
        try:
            prepared = await prepare_session(candidate, renewal_id=attempt["id"])
        except BaseException as exc:
            metrics = getattr(exc, "session_metrics", None)
            if metrics is not None:
                for k, attr in (("requests", "requests"), ("response_bytes", "bytes")):
                    setattr(transport, attr, getattr(transport, attr) - attempt["reserved"][k] + metrics[k])
            attempt.update(
                status="failed" if isinstance(exc, ValueError) else "interrupted",
                reason=str(exc) if isinstance(exc, ValueError) else type(exc).__name__,
                metrics=metrics or dict(attempt["reserved"]),
                estimated_cost=metrics is None,
            )
            self.stop_reason = "browser_renewal_failed"
            e.persist()
            if not isinstance(exc, ValueError):
                raise
            return False
        for k, attr in (("requests", "requests"), ("response_bytes", "bytes")):
            setattr(transport, attr, getattr(transport, attr) - attempt["reserved"][k] + prepared[k])
        renewed = repair_transport(request)
        if self.verified(attempt, renewed.profile) is None:
            await renewed.close()
            raise ValueError("Browser renewal promotion did not verify its declared exports")
        renewed.requests, renewed.bytes = transport.requests, transport.bytes
        renewed.engines.update(transport.engines)
        e.discovery.transport = renewed
        attempt.update(
            status="verified",
            revision=renewed.profile.data["revision"],
            metrics=dict(requests=prepared["requests"], response_bytes=prepared["response_bytes"]),
        )
        self.grant(ordinal, attempt)
        self.stop_reason = ""
        e.limit_reason = ""
        e.persist()
        e.refill()
        return True

    def report(self):
        return dict(
            attempts=copy.deepcopy(self.state["attempts"]),
            pending_targets=sorted(self.state["targets"]),
            replay_grants=sorted(self.state["grants"]),
            attempts_this_run=self.attempts_this_run,
            stop_reason=self.stop_reason,
            estimated_cost=any(a.get("estimated_cost") for a in self.state["attempts"]),
        )
