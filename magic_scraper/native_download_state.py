"""Validate and export bounded native download evidence independently of file joins."""

import hashlib
import math
from typing import Literal

from pydantic import Field

from .artifacts import atomic_write
from .batch import no_symlink
from .models import Model
from .native_download_spec import RESPONSE_HEADERS, TRANSIENT_ERRORS
from .native_downloads import full_hash
from .recipes import canonical
from .transport import classify
from .browser_inspection import response_summary


class Response(Model):
    id: str = Field(pattern=r"^[a-f0-9]{64}$")
    run: str = Field(pattern=r"^[a-f0-9]{32}$")
    source: Literal["browser_fetch", "playwright_response"] = "browser_fetch"
    fetch_id: str | None = Field(default=None, min_length=1, max_length=1000)
    frame_id: str | None = Field(default=None, max_length=1000)
    network_id: str | None = Field(default=None, min_length=1, max_length=1000)
    redirected_from_fetch_id: str | None = Field(default=None, min_length=1, max_length=1000)
    request_token: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    frame_token: str | None = Field(default=None, pattern=r"^(?:[a-f0-9]{32})?$")
    post_data_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    url: str = Field(max_length=8000)
    url_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    method: str = Field(max_length=20)
    action_id: str = Field(max_length=100)
    phase: str = Field(max_length=100)
    target_id: str = Field(max_length=100)
    profile_identity: str | None = Field(max_length=1000)
    response_state: Literal["observed", "blocked_before_request", "not_observed"]
    admitted: bool
    at: float = Field(ge=0, allow_inf_nan=False)
    redirected_from: str | None = None
    blocked: str = ""
    status: int | None = Field(default=None, ge=100, le=599)
    transport_error: str = Field(default="", max_length=1000)
    headers: dict[str, str] = Field(default_factory=dict)
    metadata_incomplete: Literal[
        "",
        "native_header_count_limit",
        "native_header_byte_limit",
        "native_duplicate_response_header",
        "ordinary_ambiguous_response_header",
        "ordinary_request_provenance_missing",
        "ordinary_redirect_provenance_missing",
        "ordinary_response_metadata_unavailable",
    ] = ""
    classification: str = ""
    responded_at: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    retry_at: float | None = Field(default=None, ge=0, le=253402300799, allow_inf_nan=False)
    retry_reason: str = ""


class Download(Model):
    id: str = Field(pattern=r"^[a-f0-9]{64}$")
    run: str = Field(pattern=r"^[a-f0-9]{32}$")
    ordinal: int = Field(ge=0)
    url: str = Field(max_length=8000)
    url_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    action_id: str = Field(max_length=100)
    phase: str = Field(max_length=100)
    target_id: str = Field(max_length=100)
    outcome: Literal["saved", "failed", "interrupted", "uncommitted"]
    at: float = Field(ge=0, allow_inf_nan=False)
    finished_at: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    failure: str = Field(default="", max_length=1000)
    sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    bytes: int | None = Field(default=None, ge=0)
    capture_id: str | None = None
    correlation: Literal["not_applicable", "candidate", "ambiguous", "unmatched"]
    response_candidates: list[str]
    ordinary_metadata_incomplete: Literal["", "ordinary_metadata_budget"] = ""


def validate_native(e):
    responses, downloads, retries = e.native_responses, e.native_download_events, e.native_retries
    options = e.request.native_downloads
    if options is None:
        if responses or downloads or retries:
            raise ValueError("Native download policy changed")
        return
    if len(responses) > options.max_responses or len(downloads) > options.max_download_events:
        raise ValueError("Native evidence inventory exceeds requested bounds")
    profile = e.discovery.transport.profile
    identity = profile.data["id"] if profile else None
    networks = {r["native_response_id"]: r for r in e.network if r.get("native_response_id")}

    def action(key):
        if key and not key.startswith("bootstrap:") and key not in e.replay_actions:
            raise ValueError("Native evidence action is missing")

    for key, raw in responses.items():
        row = Response.model_validate(raw, strict=True)
        action(row.action_id)
        network = networks.get(key, {})
        ordinary = row.source == "playwright_response"
        if ordinary:
            if (
                row.fetch_id is not None
                or row.frame_id is not None
                or row.network_id is not None
                or row.redirected_from_fetch_id is not None
                or row.request_token is None
                or row.frame_token is None
                or row.post_data_sha256 is None
                or network.get("response_source") != row.source
                or network.get("request_url_sha256") != row.url_sha256
                or network.get("admitted", False) != row.admitted
                or any(
                    network.get(k) != raw.get(k) for k in ("request_token", "frame_token", "post_data_sha256")
                )
                or row.response_state == "observed"
                and not row.frame_token
            ):
                raise ValueError("Ordinary response request provenance corrupt")
            expected_id = full_hash(row.run + ":ordinary:" + row.request_token)
        else:
            if (
                row.fetch_id is None
                or row.frame_id is None
                or any(raw.get(k) is not None for k in ("request_token", "frame_token", "post_data_sha256"))
            ):
                raise ValueError("Native response source provenance corrupt")
            if row.network_id is not None and (
                row.network_id != network.get("native_network_id")
                or not row.redirected_from_fetch_id
                or row.redirected_from_fetch_id != network.get("native_redirect_parent_fetch_id")
                or network.get("interception") != "browser_fetch_redirect"
            ):
                raise ValueError("Native redirect request provenance corrupt")
            expected_id = full_hash(row.run + ":" + row.fetch_id)
        if (
            row.id != key
            or key != expected_id
            or row.profile_identity != identity
            or any(network.get(k, "") != raw[k] for k in ("action_id", "target_id", "phase", "url", "method"))
        ):
            raise ValueError("Native response request identity corrupt")
        if (
            set(row.headers) - RESPONSE_HEADERS
            or len(row.headers) > options.max_header_count
            or sum(len(k.encode()) + len(v.encode()) for k, v in row.headers.items())
            > options.max_header_bytes
        ):
            raise ValueError("Native response header policy or bound changed")
        if row.redirected_from:
            parent = responses.get(row.redirected_from, {})
            if (
                parent.get("run") != row.run
                or parent.get("classification") != "redirect"
                or (ordinary and parent.get("source") != "playwright_response")
            ):
                raise ValueError("Native redirect provenance corrupt")
        if row.response_state == "observed":
            expected = (
                "redirect"
                if row.status is not None and 300 <= row.status < 400
                else classify(row.status, "", row.headers.get("content-type", ""), row.headers)
            )
            if (
                not row.admitted
                or row.responded_at is None
                or row.responded_at < row.at
                or row.classification != expected
            ):
                raise ValueError("Native response classification corrupt")
        elif row.response_state == "blocked_before_request" and (row.admitted or not row.blocked):
            raise ValueError("Native blocked request evidence corrupt")

    for key, raw in downloads.items():
        row = Download.model_validate(raw, strict=True)
        action(row.action_id)
        if key != row.id or key != full_hash(row.run + ":download:" + str(row.ordinal)):
            raise ValueError("Native download identity corrupt")
        if row.response_candidates != sorted(set(row.response_candidates)):
            raise ValueError("Native response candidates are not unique")
        expected = (
            "not_applicable"
            if row.url in {"blob:", "data:"}
            else "ambiguous"
            if len(row.response_candidates) > 1
            else "candidate"
            if row.response_candidates
            else "unmatched"
        )
        if row.correlation != expected or expected == "not_applicable" and row.response_candidates:
            raise ValueError("Native download correlation corrupt")
        for source in row.response_candidates:
            response = responses.get(source, {})
            if any(response.get(k) != raw[k] for k in ("run", "url_sha256", "action_id", "target_id")):
                raise ValueError("Native download candidate provenance corrupt")
        if row.outcome == "saved":
            capture = e.browser_files.get(row.capture_id, {})
            if any(capture.get(k) != raw[k] for k in ("sha256", "bytes", "action_id", "target_id")):
                raise ValueError("Native saved download capture missing")
            if capture.get("inspection") is not None and capture["inspection"][
                "response"
            ] != response_summary(raw, responses, scheme=capture["scheme"]):
                raise ValueError("Browser inspection differs from native response candidates")
        elif row.capture_id:
            raise ValueError("Native unfinished download claims a saved capture")
    if len(retries) > len(e.action_nodes) + 1:
        raise ValueError("Native retry inventory exceeds branch inventory")
    latest = {t["action_id"]: t for t in e.transitions}
    for key, row in retries.items():
        if key != "root":
            action(key)
        allowed_actions = {"", key}
        if key != "root":
            parent = e.replay_actions[key]["parent_state"]
            allowed_actions.update(a["id"] for a in e.states[parent]["path"])
        history = row.get("history", [])
        if (
            set(row) != {"key", "attempts", "status", "not_before", "history"}
            or row["key"] != key
            or type(row["attempts"]) is not int
            or not 1 <= row["attempts"] == len(history) <= 20
            or row["status"] not in {"pending", "failed", "succeeded"}
        ):
            raise ValueError("Native retry history corrupt")
        for attempt in history:
            if (
                set(attempt) != {"at", "reason", "response_ids", "retryable", "not_before"}
                or type(attempt["at"]) not in (int, float)
                or not math.isfinite(attempt["at"])
                or type(attempt["retryable"]) is not bool
            ):
                raise ValueError("Native retry attempt shape corrupt")
            ids = attempt.get("response_ids", [])
            if not ids or len(set(ids)) != len(ids) or any(i not in responses for i in ids):
                raise ValueError("Native retry response provenance corrupt")
            sources = [responses[i] for i in ids]
            if len({r["run"] for r in sources}) != 1 or any(
                (r["action_id"] not in allowed_actions and not r["action_id"].startswith("bootstrap:"))
                or r.get("responded_at", math.inf) > attempt["at"]
                for r in sources
            ):
                raise ValueError("Native retry branch provenance corrupt")
            if any(
                r["response_state"] != "observed" or r["classification"] in {"accessible", "redirect"}
                for r in sources
            ):
                raise ValueError("Native retry response was not a failure")
            if attempt.get("retryable"):
                deadline = attempt.get("not_before")
                if (
                    type(deadline) not in (int, float)
                    or not math.isfinite(deadline)
                    or deadline < attempt.get("at", math.inf)
                ):
                    raise ValueError("Native retry deadline corrupt")
                for source in sources:
                    if (
                        source.get("metadata_incomplete")
                        or source.get("retry_at", 0) is None
                        or deadline < source.get("retry_at", 0)
                        or not options.retry_http
                        or not (
                            source.get("status") in options.retry_statuses
                            or options.retry_transport_errors
                            and source.get("transport_error") in TRANSIENT_ERRORS
                        )
                    ):
                        raise ValueError("Native retry violates response policy or deadline")
            elif attempt.get("not_before") is not None:
                raise ValueError("Native nonretryable response has a retry deadline")
        if row["status"] == "succeeded":
            if row["not_before"] is not None or not (
                e.root_id if key == "root" else latest.get(key, {}).get("status") == "observed"
            ):
                raise ValueError("Native retry success lacks an observed branch")
        elif row["not_before"] != history[-1]["not_before"]:
            raise ValueError("Native retry current deadline differs from history")
        elif (row["status"] == "pending") != history[-1]["retryable"]:
            raise ValueError("Native retry status differs from history")
    for transition in e.transitions:
        ids = transition.get("native_response_ids", [])
        if transition["status"] == "retry_wait" and (not ids or transition["action_id"] not in retries):
            raise ValueError("Native retry transition lacks evidence")
        if any(i not in responses for i in ids):
            raise ValueError("Native transition response missing")


def export_native(e):
    artifacts = {}
    for name, rows in (
        ("native_responses", e.native_responses),
        ("native_downloads", e.native_download_events),
        ("native_retries", e.native_retries),
    ):
        path = e.output / (name.replace("_", "-") + ".jsonl")
        no_symlink(path)
        atomic_write(path, "".join(canonical(rows[key]) + "\n" for key in sorted(rows)))
        artifacts[name] = dict(
            path=str(path),
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            bytes=path.stat().st_size,
            rows=len(rows),
        )
    return artifacts
