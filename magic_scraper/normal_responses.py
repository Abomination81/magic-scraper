"""Metadata-only observations of ordinary browser export responses.

Request admission remains owned by Branch.route. Tokens identify actual objects
within one branch; they are not CDP request IDs. No body fetch or replay occurs.
"""

import asyncio
import re
import time
import uuid

from .native_download_spec import response_headers
from .native_downloads import full_hash
from .urls import safe_url


def ordinary_headers(values, options):
    headers, incomplete = response_headers(values, options)
    if incomplete:
        return headers, incomplete
    # headers_array may already contain combined fields. A valid HTTP-date has
    # one comma; accepting a parsed prefix could silently shorten a cooldown.
    date = r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), \d{2} [A-Z][a-z]{2} \d{4} \d{2}:\d{2}:\d{2} GMT"
    for key, value in headers.items():
        combined = "\n" in value or "\r" in value
        if key == "retry-after":
            combined |= not (value.strip().isdigit() or re.fullmatch(date, value.strip()))
        elif key == "content-length":
            combined |= not value.strip().isdigit()
        elif key in {"content-type", "content-disposition", "cf-mitigated", "location"}:
            combined |= "," in re.sub(r'"(?:[^"\\]|\\.)*"', "", value)
        if combined:
            return headers, "ordinary_ambiguous_response_header"
    return headers, ""


class NormalResponses:
    def __init__(self, native):
        self.native, self.branch = native, native.branch
        self.rows, self.frames, self.tasks, self.errors = {}, {}, set(), []
        self.responses = {}
        self.scheduled = set()
        self.incomplete_actions = set()

    def start(self, response, record, *, download=False):
        request = response.request
        if request.redirected_from is not None:
            return  # Browser Fetch owns redirect admission and response evidence.
        if request in self.scheduled or record.get("native_response_id"):
            return
        self.responses[request] = (response, record)
        mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        attachment = "attachment" in response.headers.get("content-disposition", "").lower()
        if (
            not download
            and not attachment
            and not (
                request.is_navigation_request()
                and mime
                in {"application/octet-stream", "text/csv", "application/zip", "application/vnd.ms-excel"}
            )
        ):
            if not any(
                self.matches(request, record, page, row) for page, row in self.native.downloads.values()
            ):
                return
        self.scheduled.add(request)
        if len(self.tasks) >= self.native.options.max_pending_events:
            self.incomplete_actions.add(record.get("action_id", ""))
            if not self.errors:
                self.errors.append(ValueError("ordinary_pending_event_budget"))
            self.branch.e.limit_reason = "ordinary_pending_event_budget"
            return
        task = asyncio.create_task(self.observe(response, record))
        self.tasks.add(task)
        task.add_done_callback(self.finished)

    @staticmethod
    def matches(request, record, page, row):
        try:
            return (
                request.frame.page is page
                and full_hash(request.url) == row["url_sha256"]
                and record.get("action_id", "") == row["action_id"]
            )
        except Exception:
            return False

    def download(self, download, row):
        for request, (response, record) in list(self.responses.items()):
            if self.matches(request, record, download.page, row):
                self.start(response, record, download=True)

    def finished(self, task):
        if task not in self.tasks:
            return
        self.tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            self.errors.append(task.exception())

    async def observe(self, response, record):
        request = response.request
        if request in self.rows:
            return self.rows[request]
        n = self.native
        if len(n.e.native_responses) >= n.options.max_responses:
            self.incomplete_actions.add(record.get("action_id", ""))
            n.limit("native_response_count_budget")
        token = uuid.uuid4().hex
        key = full_hash(n.run + ":ordinary:" + token)
        owner, frame_token = None, ""
        try:
            frame = request.frame
            owner = frame.page
            frame_token = self.frames.setdefault(frame, uuid.uuid4().hex)
        except Exception:
            pass  # Missing ownership cannot become an eligible download join.
        profile = n.e.discovery.transport.profile
        value = dict(
            id=key,
            run=n.run,
            source="playwright_response",
            request_token=token,
            frame_token=frame_token,
            post_data_sha256=full_hash(request.post_data or ""),
            url=safe_url(request.url),
            url_sha256=full_hash(request.url),
            method=request.method,
            action_id=record.get("action_id", ""),
            phase=record.get("phase", "navigation"),
            target_id=record.get("target_id", ""),
            profile_identity=profile.data["id"] if profile else None,
            response_state="pending",
            admitted=record.get("admitted") is True,
            at=time.time(),
        )
        self.rows[request] = value
        n.requests["ordinary:" + token] = value
        n.owners[key] = owner
        n.e.native_responses[key] = value
        record.update(
            native_response_id=key,
            response_source="playwright_response",
            request_token=token,
            frame_token=frame_token,
            post_data_sha256=value["post_data_sha256"],
            request_url_sha256=value["url_sha256"],
        )
        if not value["admitted"] or owner is None:
            value.update(
                response_state="not_observed", metadata_incomplete="ordinary_request_provenance_missing"
            )
            return value
        try:
            async with asyncio.timeout(self.branch.e.request.timeout):
                # This queries existing protocol metadata, never the response body.
                values = await response.headers_array()
                headers, incomplete = ordinary_headers(values, n.options)
                n.observed(
                    value,
                    response.status,
                    "",
                    headers,
                    incomplete,
                    request.url,
                    request.method,
                    request.post_data,
                )
        except (TimeoutError, asyncio.CancelledError):
            value.update(
                response_state="not_observed", metadata_incomplete="ordinary_response_metadata_unavailable"
            )
            raise
        except Exception:
            value.update(
                response_state="not_observed", metadata_incomplete="ordinary_response_metadata_unavailable"
            )
            raise
        return value

    async def wait(self):
        while self.tasks:
            pending = list(self.tasks)
            await asyncio.gather(*pending, return_exceptions=True)
            for task in pending:
                self.finished(task)
        if self.errors:
            raise self.errors[0]

    async def close(self):
        for task in list(self.tasks):
            task.cancel()
        if self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)
