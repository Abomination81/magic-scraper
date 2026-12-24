"""Native request/response evidence; download associations remain explicit candidates."""

import hashlib
import math
import time
import uuid
from .native_download_spec import NativeHTTPFailure, TRANSIENT_ERRORS, response_headers, retry_deadline
from .transport import classify
from .urls import origin, safe_url


def full_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


class NativeDownloads:
    def __init__(self, branch):
        self.branch, self.e = branch, branch.e
        self.options = self.e.request.native_downloads
        self.run = uuid.uuid4().hex
        self.requests, self.owners, self.downloads = {}, {}, {}
        from .normal_responses import NormalResponses

        self.normal = NormalResponses(self)

    def limit(self, reason):
        from .explore import LimitReached

        self.e.limit_reason = reason
        raise LimitReached(reason)

    def started(self, event, request, record):
        if len(self.e.native_responses) >= self.options.max_responses:
            self.limit("native_response_count_budget")
        key = full_hash(self.run + ":" + event["requestId"])
        profile = self.e.discovery.transport.profile
        value = dict(
            id=key,
            run=self.run,
            fetch_id=event["requestId"],
            frame_id=event.get("frameId", ""),
            url=safe_url(request.url),
            url_sha256=full_hash(request.url),
            method=request.method,
            action_id=record.get("action_id", ""),
            phase=record.get("phase", "navigation"),
            target_id=record.get("target_id", ""),
            profile_identity=profile.data["id"] if profile else None,
            response_state="pending",
            admitted=False,
            at=time.time(),
        )
        parent = self.requests.get(event.get("redirectedRequestId"))
        if event.get("networkId"):
            value["network_id"] = event["networkId"]
            record["native_network_id"] = event["networkId"]
        if event.get("redirectedRequestId"):
            value["redirected_from_fetch_id"] = event["redirectedRequestId"]
            record["native_redirect_parent_fetch_id"] = event["redirectedRequestId"]
        if parent:
            value["redirected_from"] = parent["id"]
        self.requests[event["requestId"]] = value
        self.owners[key] = request.owner
        self.e.native_responses[key] = value
        record["native_response_id"] = key
        return value

    def admitted(self, event, record):
        value = self.requests[event["requestId"]]
        value["admitted"] = not bool(record.get("blocked"))
        if record.get("blocked"):
            value.update(response_state="blocked_before_request", blocked=record["blocked"])

    async def response(self, event):
        value = self.requests.get(event["requestId"])
        if value is None:
            return  # Normal Network-ID requests belong to the existing capture path.
        if value["response_state"] != "pending" or not value["admitted"]:
            raise ValueError("Native response lacks one admitted request")
        if event.get("frameId", "") != value["frame_id"]:
            raise ValueError("Native response frame differs from request")
        if (
            full_hash(event["request"]["url"]) != value["url_sha256"]
            or event["request"]["method"] != value["method"]
        ):
            raise ValueError("Native response URL or method differs from request")
        headers, incomplete = response_headers(event.get("responseHeaders", []), self.options)
        status, error = event.get("responseStatusCode"), event.get("responseErrorReason", "")
        request = event["request"]
        self.observed(
            value,
            status,
            error,
            headers,
            incomplete,
            request["url"],
            request["method"],
            request.get("postData"),
        )

    def observed(self, value, status, error, headers, incomplete, raw_url, method, post_data):
        state = classify(status, "", headers.get("content-type", ""), headers)
        value.update(
            response_state="observed",
            status=status,
            transport_error=error,
            headers=headers,
            metadata_incomplete=incomplete,
            classification=state,
            responded_at=time.time(),
        )
        if status is not None and 300 <= status < 400:
            value["classification"] = "redirect"
            return
        if status in self.options.retry_statuses:
            at, reason = retry_deadline(headers, 1)
            value.update(retry_at=at, retry_reason=reason)
        if not self.export_response(value):
            return  # Admission of an ordinary asset redirect is not a download failure.
        if state != "accessible" and getattr(self.e, "renewal", None):
            records = [r for r in self.e.network if r.get("native_response_id") == value["id"]]
            self.e.renewal.observe("response", value["id"], state, records)
        access = self.e.discovery.transport.access
        if status in self.options.retry_statuses:
            if incomplete or at is None:
                previous = access.states.get(origin(raw_url), {})
                access.states[origin(raw_url)] = {**previous, "native_retry_hold": incomplete or reason}
            else:
                previous_deadline = access.states.get(origin(raw_url), {}).get("retry_at", 0)
                access.observe(
                    raw_url, "rate_limited", {"retry-after": str(math.ceil(max(0, at - time.time())))}
                )
                access.states[origin(raw_url)]["retry_at"] = max(at, previous_deadline)
        elif state in {"authentication_required", "forbidden", "challenge"}:
            access.observe(
                raw_url,
                state,
                headers,
                operation=self.e.discovery.transport.operation_key(raw_url, method, post_data),
            )

    def download_started(self, download, target, active):
        if len(self.e.native_download_events) >= self.options.max_download_events:
            self.limit("native_download_event_budget")
        key = full_hash(self.run + ":download:" + str(len(self.downloads)))
        row = dict(
            id=key,
            run=self.run,
            ordinal=len(self.downloads),
            url=safe_url(download.url)
            if download.url.startswith(("http:", "https:"))
            else download.url.split(":", 1)[0] + ":",
            url_sha256=full_hash(download.url),
            target_id=target.id,
            action_id=active.get("action_id", ""),
            phase=active.get("phase", "navigation"),
            outcome="pending",
            at=time.time(),
        )
        self.downloads[key] = (download.page, row)
        self.e.native_download_events[key] = row
        self.normal.download(download, row)
        return row

    def download_finished(self, row, *, sha256=None, size=None, error=None):
        row.update(outcome="failed" if error else "transferred", finished_at=time.time())
        if error:
            # Playwright errors may contain private source URLs. Keep a bounded type label.
            row["failure"] = "canceled" if "canceled" in str(error).lower() else type(error).__name__
        else:
            row.update(sha256=sha256, bytes=size)

    def correlate(self):
        # A child can download before descriptors assign its stable target ID.
        # Refresh only from its actual page object after target resolution.
        targets = self.branch.targets.pages
        for value in self.requests.values():
            owner = self.owners.get(value["id"])
            target = targets.get(owner)
            if target and target.id:
                value["target_id"] = target.id
        for page, row in self.downloads.values():
            if row["action_id"] in self.normal.incomplete_actions and not row.get("capture_id"):
                row["ordinary_metadata_incomplete"] = "ordinary_metadata_budget"
            target = targets.get(page)
            if target and target.id:
                row["target_id"] = target.id
            if row["url"].startswith(("blob:", "data:")):
                row.update(correlation="not_applicable", response_candidates=[])
                continue
            candidates = sorted(
                v["id"]
                for v in self.requests.values()
                if self.owners.get(v["id"]) is page
                and v["url_sha256"] == row["url_sha256"]
                and v["action_id"] == row["action_id"]
            )
            row.update(
                response_candidates=candidates,
                correlation="ambiguous"
                if len(candidates) > 1
                else "candidate"
                if candidates
                else "unmatched",
            )

    def failure(self):
        self.correlate()
        bad = [
            v
            for v in self.requests.values()
            if v["response_state"] == "observed"
            and v["classification"] not in {"accessible", "redirect"}
            and self.export_response(v)
        ]
        if not bad:
            return None
        retryable = self.options.retry_http and all(
            not v["metadata_incomplete"]
            and (
                v.get("status") in self.options.retry_statuses
                or self.options.retry_transport_errors
                and v.get("transport_error") in TRANSIENT_ERRORS
            )
            and v.get("retry_at", 0) is not None
            for v in bad
        )
        deadlines = [v["retry_at"] for v in bad if v.get("retry_at") is not None]
        kind = next(
            (
                v["classification"]
                for v in bad
                if v["classification"] in {"authentication_required", "forbidden", "challenge"}
            ),
            bad[0]["classification"],
        )
        return NativeHTTPFailure(
            dict(
                reason="native_download:" + kind,
                retryable=bool(retryable),
                response_ids=[v["id"] for v in bad],
                retry_at=max(deadlines, default=0),
            )
        )

    def export_response(self, value):
        if not value.get("network_id"):
            return True
        headers = value.get("headers", {})
        return (
            "attachment" in headers.get("content-disposition", "").lower()
            or headers.get("content-type", "").split(";", 1)[0].strip().lower()
            in {"application/octet-stream", "text/csv", "application/zip", "application/vnd.ms-excel"}
            or any(value["id"] in row.get("response_candidates", []) for _, row in self.downloads.values())
        )

    def closed(self):
        self.correlate()
        for _, row in self.downloads.values():
            if row["outcome"] in {"pending", "transferred"}:
                row["outcome"] = "interrupted" if row["outcome"] == "pending" else "uncommitted"
        for value in self.requests.values():
            if value["response_state"] == "pending":
                value["response_state"] = "not_observed"
