"""Validate sealed renewal ownership, operation evidence, attempts and grants."""

import math

from .access import REPAIR
from .browser_repair_spec import preparation_contract, probe_bindings, probe_contexts
from .credentials import fingerprint


def hexadecimal(value, length):
    return isinstance(value, str) and len(value) == length and all(c in "0123456789abcdef" for c in value)


def costs(value):
    return (
        isinstance(value, dict)
        and set(value) == {"requests", "response_bytes"}
        and all(type(v) is int and v >= 0 for v in value.values())
    )


def validate_renewal(e):
    try:
        check(e)
    except (KeyError, TypeError, IndexError, AttributeError, ValueError, AssertionError):
        raise ValueError("UI browser renewal evidence or attempt state corrupt") from None


def require(condition):
    if not condition:
        raise ValueError("Invalid browser renewal evidence")


def check(e):
    r = e.renewal.state
    require(set(r) == {"version", "contract", "targets", "attempts", "grants"})
    require(
        r["version"] == 1 and r["contract"] == fingerprint(preparation_contract(e.request.session_repair))
    )
    require(
        isinstance(r["targets"], dict) and isinstance(r["grants"], dict) and isinstance(r["attempts"], list)
    )
    require(len(r["attempts"]) <= e.request.max_session_repair_attempts)
    require(len(r["targets"]) <= len(e.action_nodes) + 1)
    profile = e.discovery.transport.profile
    probes = probe_contexts(e.request, profile)
    bindings = set(probe_bindings(e.request, profile))
    records = {}
    for record in e.network:
        context = record.get("renewal_context")
        if context is None:
            continue
        require(set(context) == {"id", "binding", "export"})
        require(hexadecimal(context["id"], 32) and context["id"] not in records)
        require(context["binding"] == "" or hexadecimal(context["binding"], 64))
        require(context["export"] == "" or hexadecimal(context["export"], 64))
        records[context["id"]] = record

    def evidence(value, key):
        require(key == "root" or key in e.action_nodes)
        require(set(value) == {"key", "reason", "issues", "id"})
        require(value["key"] == key)
        require(value["id"] == fingerprint({k: v for k, v in value.items() if k != "id"}))
        require(isinstance(value["reason"], str) and len(value["reason"]) <= 1000)
        require(isinstance(value["issues"], list) and value["issues"])
        seen, pairs = set(), set()
        for issue in value["issues"]:
            require(set(issue) == {"kind", "source_id", "classification", "contexts"})
            source_id, kind = issue["source_id"], issue["kind"]
            require((kind, source_id) not in seen)
            seen.add((kind, source_id))
            if kind == "file":
                source = e.browser_files[source_id]
                require(source["inspection"]["eligible"] is False)
                require(source["inspection"]["classification"] == issue["classification"])
                url = source["download_url"]
            else:
                require(kind == "response")
                source = e.native_responses[source_id]
                require(source["response_state"] == "observed")
                require(source["classification"] == issue["classification"])
                require(issue["classification"] not in {"accessible", "redirect"})
                url = source["url"]
            require(issue["contexts"] == sorted(set(issue["contexts"])))
            for context_id in issue["contexts"]:
                row = records[context_id]
                require(not row.get("blocked") and row["url"] == url)
                require(row.get("action_id", "") == source["action_id"])
                if kind == "response":
                    require(row.get("native_response_id") == source_id)
                pairs.add((row["renewal_context"]["binding"], row["renewal_context"]["export"]))
        return pairs

    for key, value in r["targets"].items():
        evidence(value, key)
    ids, aggregate = set(), dict(requests=0, response_bytes=0)
    for ordinal, attempt in enumerate(r["attempts"]):
        require(hexadecimal(attempt["id"], 32) and attempt["id"] not in ids)
        ids.add(attempt["id"])
        require(attempt["profile_identity"] == profile.data["id"])
        require(type(attempt["before_revision"]) is int and attempt["before_revision"] >= 0)
        require(isinstance(attempt["at"], (int, float)) and math.isfinite(attempt["at"]))
        require(costs(attempt["reserved"]))
        require(attempt["reserved"]["requests"] >= 1 and attempt["reserved"]["response_bytes"] >= 1024)
        require(attempt["status"] in {"started", "failed", "interrupted", "verified"})
        if attempt["status"] == "started":
            require(ordinal == len(r["attempts"]) - 1 and "metrics" not in attempt)
            used = attempt["reserved"]
        else:
            require(costs(attempt["metrics"]))
            used = attempt["metrics"]
        for k in aggregate:
            aggregate[k] += used[k]
        if attempt["status"] == "verified":
            require(type(attempt["revision"]) is int and attempt["revision"] > attempt["before_revision"])
        keys = set()
        require(attempt["targets"])
        for target in attempt["targets"]:
            key = target["key"]
            require(key not in keys)
            keys.add(key)
            if key == "profile":
                require(set(target) == {"key", "target", "bindings"})
                require(target["target"] == "" and set(target["bindings"]) == bindings)
            else:
                require(set(target) == {"key", "target", "bindings", "evidence"})
                value = target["evidence"]
                pairs = evidence(value, key)
                require(target["target"] == value["id"])
                require(
                    value["reason"]
                    in {p + s for p in ("browser_download:", "native_download:") for s in REPAIR}
                )
                require(all(i["classification"] in REPAIR and i["contexts"] for i in value["issues"]))
                require(
                    not any(
                        i["kind"] == "response"
                        and e.native_responses[i["source_id"]].get("metadata_incomplete")
                        for i in value["issues"]
                    )
                )
                require(pairs and pairs <= probes)
                require(target["bindings"] == sorted({p[0] for p in pairs}))
            require(target["bindings"] == sorted(set(target["bindings"])) and target["bindings"])
        replayed = attempt.get("replayed", {})
        require(set(replayed) <= keys - {"profile"})
        require(all(v in {"observed", "failed", "retry_wait"} for v in replayed.values()))
        require(not replayed or attempt["status"] == "verified")
    for k, total in aggregate.items():
        require(total <= e.totals[k])
    for key, grant in r["grants"].items():
        require(set(grant) == {"attempt", "target"})
        require(type(grant["attempt"]) is int and 0 <= grant["attempt"] < len(r["attempts"]))
        attempt = r["attempts"][grant["attempt"]]
        require(attempt["status"] == "verified" and key not in attempt.get("replayed", {}))
        require(r["targets"][key]["id"] == grant["target"])
        require(any(t["key"] == key and t["target"] == grant["target"] for t in attempt["targets"]))
