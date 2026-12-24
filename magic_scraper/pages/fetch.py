"""Scope-checked requests and declared JSON reads."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from ..discovery import WRITE
from ..models import Observation
from ..page_extract import absolute, load_json
from ..recipes import validate_body
from ..urls import fetch_url, normalize_url, origin


def _redirect_target(location: str | None, base: str) -> str:
    """Resolve an HTTP Location while retaining the shared URL and authority checks."""
    resolved = absolute(location, base)
    if not resolved or not location or WRITE.search(resolved):
        # Leave a rejected action intact for the normal per-hop check.
        return resolved
    value = location.strip()
    target = urlsplit(resolved)
    reference = urlsplit(value)
    path = reference.path
    if not path:
        # urljoin inherits the old query for an explicit empty '?'.
        if not reference.query and "?" in value.partition("#")[0]:
            return target._replace(query="").geturl()
        return resolved

    # urljoin drops empty components of relative paths. Merge the original
    # segments instead, keeping the validated authority even for a leading //.
    if not path.startswith("/"):
        path = urlsplit(base).path.rpartition("/")[0] + "/" + path
    segments = path.split("/")[1:]
    result = []
    for index, segment in enumerate(segments):
        # Only entire dot segments have special meaning. Never decode %2F.
        dots = segment.lower().replace("%2e", ".")
        if dots not in (".", ".."):
            result.append(segment)
            continue
        if dots == ".." and result:
            result.pop()
        if index == len(segments) - 1:
            result.append("")
    return target._replace(path="/" + "/".join(result)).geturl()


def _rules_stop(discovery, url: str, recovery: dict | None) -> str:
    if origin(url) in discovery.robots:
        return "robots_disallow"
    failure = discovery.rules_failure(url)
    state = failure.get("state")
    # An incomplete response may be missing a Disallow directive.
    if state == "invalid_rules_response" or (state == "out_of_scope" and "redirect_host" in failure):
        if recovery is not None and not recovery:
            recovery.update(failure)
        return ""
    if state in ("challenge", "rate_limited") and discovery.transport.access.gate(url) == state:
        if recovery is not None:
            recovery.clear()
            recovery.update(failure)
        return state
    return "robots_unavailable"


def _record(trace: list[dict] | None, obs: Observation, documents, before_http: int = 0) -> None:
    used_http = getattr(documents, "http_requests", 0) > before_http
    if documents is not None:
        obs.engine = "httpx" if used_http else "chromium"
    if trace is None:
        return
    hop = {"host": urlsplit(obs.url).hostname, "state": obs.state, "status_code": obs.status_code}
    if obs.error in ("ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout"):
        hop["timeout_type"] = obs.error
    elif obs.error and re.fullmatch(r"[A-Za-z0-9_]{1,64}Error", obs.error):
        hop["error"] = obs.error
    if obs.state == "network_error" and (reason := getattr(documents, "failure_reason", None)):
        hop["browser_reason"] = reason
    if used_http:
        hop["transport"] = "httpx"
    incomplete_status = obs.incomplete_status_code
    if incomplete_status is None and obs.error == "DocumentBodyTimeoutError":
        if failed := getattr(documents, "failed_body_response", None):
            incomplete_status = failed[0]
    if incomplete_status is not None:
        hop.update(status_code=incomplete_status, body_incomplete=True)
    trace.append(hop)


async def fetch(discovery, url, *, binary=False, htmx=False, documents=None, rules_recovery=None, trace=None):
    """Check each HTTP hop, including redirects reached via a browser subresource."""
    transport = discovery.transport
    seen = set()
    if documents is not None:
        documents.http_origin = ""
    for _ in range(6):
        stop = ""
        if fetch_url(url) in seen:
            stop = "redirect_loop"
        elif not transport.in_scope(url):
            stop = "out_of_scope"
        elif WRITE.search(url):
            stop = "potential_write_action"
        elif not await transport.public_address(url):
            stop = "address_rejected"
        elif not await discovery.robots_allowed(url):
            stop = _rules_stop(discovery, url, rules_recovery)
        if stop:
            return Observation(url=url, requested_url=url, state=stop)
        seen.add(fetch_url(url))
        options = {}
        if documents is not None:
            documents.fragment = urlsplit(url).fragment
            options = {"document_client": documents, "retry_attempts": 1}
        options.update(follow_redirects=False, retain_bytes=binary, hx_request=htmx and len(seen) == 1)
        before_http = getattr(documents, "http_requests", 0)
        obs = await transport.request("GET", url, **options)
        _record(trace, obs, documents, before_http)
        if documents is not None:
            # Only retry a transient failure before headers. A response, including a
            # denial or a truncated body, must never trigger a second navigation.
            if (
                obs.state == "network_error"
                and obs.status_code is None
                and obs.incomplete_status_code is None
                and (documents.retryable_failure or obs.error == "DocumentResponseTimeoutError")
                and transport.requests < transport.policy.max_requests
                and transport._remaining_bytes() > 0
                and transport.network_retry_fits(obs.url)
            ):
                if (
                    obs.error == "NetworkError"
                    and getattr(documents, "failure_reason", None) == "net::ERR_HTTP2_PROTOCOL_ERROR"
                ):
                    await documents.prepare_protocol_retry(url)
                    if not transport.network_retry_fits(obs.url):
                        documents.http_origin = ""
                        return obs
                before_retry = documents.requests
                retry_error = obs.error
                try:
                    obs = await transport.request("GET", url, **options)
                    _record(trace, obs, documents, before_http)
                finally:
                    if documents.requests > before_retry:
                        documents.retried_errors[retry_error] += 1
        if obs.state != "accessible" or obs.status_code not in (301, 302, 303, 307, 308):
            return obs
        target = _redirect_target(obs.headers.get("location"), url)
        if not target:
            obs.state = "invalid_redirect"
            return obs
        url = target
    return Observation(url=url, requested_url=url, state="redirect_limit")


async def read_post(discovery, req, allowed):
    """Only a caller-declared JSON read. Never follow or retry a POST."""
    url = normalize_url(req.url)
    t = discovery.transport
    if (
        url not in allowed
        or WRITE.search(url)
        or not t.in_scope(url)
        or req.resource_type not in ("xhr", "fetch")
        or req.headers.get("content-type", "").lower().split(";")[0].strip() != "application/json"
    ):
        raise ValueError("not_declared_json_read")
    raw = req.post_data or ""
    if len(raw) > 200_000:
        raise ValueError("body_too_large")
    body = load_json(raw)
    validate_body(url, body, True)
    if not await t.public_address(url) or not await discovery.robots_allowed(url):
        raise ValueError("post_not_allowed")
    obs = await t.request(
        "POST",
        url,
        read_only=True,
        json_body=body,
        follow_redirects=False,
        retry_attempts=1,
        retain_bytes=True,
    )
    if obs.status_code and 300 <= obs.status_code < 400:
        obs.state = "post_redirect"
    return obs
