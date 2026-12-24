"""Resumable read-export jobs; server completion and acquired-file completion remain distinct."""

import asyncio
import hashlib
import json
import random
import re
import time
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from filelock import FileLock, Timeout as LockTimeout

from .artifacts import atomic_write
from .batch import no_symlink
from .batch_spec import digest
from .dataset_source import decode
from .discovery import Discovery, WRITE
from .export_spec import ExportRequest
from .export_store import ExportStore
from .file_batch import FileBatchOptions, FileItem, download_batch, profile_state, repaired_states
from .models import DiscoveryRequest
from .recipes import MISSING, canonical, pointer, validate_body
from .request_templates import load_request, save_request
from .transport import Transport
from .urls import clean, normalize_url, safe_url


def retry_at(headers):
    raw = headers.get("retry-after", "")
    if not raw:
        return 0
    try:
        return time.time() + float(raw) if raw.isdigit() else parsedate_to_datetime(raw).timestamp()
    except (ValueError, TypeError, OverflowError):
        return time.time() + 1


class ExportWait(Exception):
    def __init__(self, reason, headers=None):
        super().__init__(reason)
        self.headers = headers or {}


class ExportJob:
    def __init__(self, request, output, *, client=None, initial_access=None):
        self.request, self.directory, self.client = request, Path(output).expanduser().absolute(), client
        self.store = self.transport = None
        self.started = time.monotonic()
        self.polls = self.requests = self.received = 0
        self.initial_access = initial_access or {}
        self.download_result = None

    def in_scope(self, url):
        return urlsplit(url).netloc in {
            urlsplit(self.request.recipe.url).netloc,
            *self.request.allowed_hosts,
        } and not WRITE.search(url)

    def initialize(self):
        req = self.request
        identity, revision, access = profile_state(req)
        contract = {
            "codec": 1,
            "recipe": req.recipe.model_dump(),
            "profile_identity": identity,
            "allowed_hosts": req.allowed_hosts,
            "anonymous_redirect_hosts": req.anonymous_redirect_hosts,
            "allow_private": req.allow_private,
            "respect_robots": req.respect_robots,
            "allow_html": req.allow_html,
        }
        old = self.store.get("contract")
        if old and old != contract:
            raise ValueError("Export recipe, access identity or scope changed; choose a new directory")
        self.store.validate()
        state = self.store.state()
        if state is not None and (not old or state.get("contract_hash") != digest(canonical(contract))):
            raise ValueError("Export checkpoint contract integrity failed")
        with self.store.db:
            if state is None:
                state = {
                    "phase": "new",
                    "contract_hash": digest(canonical(contract)),
                    "job_id": "",
                    "status_url": req.recipe.url if not req.recipe.submission else "",
                    "submit_attempts": 0,
                    "idempotency_key": digest(canonical([str(self.directory), contract])),
                    "polls": 0,
                    "failures": 0,
                    "next_poll_at": req.initial_retry_at,
                    "source_state": "unknown",
                    "source_complete": False,
                    "reason": "",
                    "events": 0,
                    "event_hash": "",
                    "metadata_bytes": 0,
                    "files": 0,
                    "files_hash": hashlib.sha256(b"").hexdigest(),
                    "file_metadata_bytes": 0,
                    "access": {},
                    "profile_revision": revision,
                    "snapshot": {},
                }
                self.store.set("contract", contract)
            states = {**state["access"], **self.initial_access}
            if state["profile_revision"] != revision:
                states.update(access)
            state["access"] = repaired_states(states) if req.retry_failed else states
            state["profile_revision"] = revision
            if state["phase"] == "needs_attention" and req.retry_failed and state["status_url"]:
                state.update(phase="polling", reason="", failures=0)
            if req.attach_status_url:
                if not self.in_scope(req.attach_status_url):
                    raise ValueError("Attached export status URL is outside scope")
                if (
                    state["phase"] not in {"new", "submitting", "submission_uncertain", "needs_status"}
                    and state["status_url"] != req.attach_status_url
                ):
                    raise ValueError("Cannot replace an established export status URL")
                if state["status_url"] != req.attach_status_url:
                    state.update(status_url=req.attach_status_url, phase="polling", reason="", next_poll_at=0)
                    self.store.save(state, {"kind": "attach_status", "url": req.attach_status_url})
            self.store.save(state)
        if req.recipe.submission:
            template_dir = self.directory / "requests"
            no_symlink(template_dir)
            reference = req.recipe.submission.request_ref
            saved = template_dir / (reference + ".json")
            template = load_request(reference, template_dir if saved.exists() else req.requests_dir)
            if template["url"] != req.recipe.url or template["method"] != "POST":
                raise ValueError("Export template does not match the submission endpoint")
            if template.get("body_encoding", "json") != "json":
                raise ValueError("Export submission requires a JSON request template")
            validate_body(req.recipe.url, template["body"], True)
            save_request(template["url"], "POST", template["body"], template_dir)
            self.template = template["body"]

    async def start_transport(self):
        if self.transport:
            return
        req = self.request
        policy = DiscoveryRequest(
            url=req.recipe.url,
            access_profile=req.access_profile,
            profiles_dir=req.profiles_dir,
            allowed_hosts=req.allowed_hosts,
            allow_private=req.allow_private,
            respect_robots=req.respect_robots,
            timeout=min(req.timeout, 60),
            delay=req.delay,
            max_response_bytes=req.max_response_bytes,
        )
        policy.max_requests = req.max_requests - self.requests
        policy.max_total_bytes = req.max_total_bytes - self.received
        self.transport = Transport(policy, client=self.client)
        self.transport.access.states.update(self.store.state()["access"])
        self.robots = Discovery(policy, transport=self.transport)

    async def close_transport(self):
        if self.transport:
            t, self.transport = self.transport, None
            try:
                await t.close()
            finally:
                self.requests += t.requests
                self.received += t.bytes
                state = self.store.state()
                state["access"] = t.access.states
                state["profile_revision"] = t.profile.data["revision"] if t.profile else None
                with self.store.db:
                    self.store.save(state)

    def remaining(self):
        return self.request.max_seconds - (time.monotonic() - self.started)

    async def observe(self, url, submitting=False):
        if not self.in_scope(url):
            raise ValueError("Export status or metadata URL is outside scope")
        await self.start_transport()
        if not await self.robots.robots_allowed(url):
            raise ValueError("Export robots policy is unavailable or disallows this URL")
        kwargs = {"retry_attempts": 1, "follow_redirects": False}
        if submitting:
            submission = self.request.recipe.submission
            kwargs.update(
                json_body=self.template,
                read_only=True,
                idempotency_header=submission.idempotency_header,
                idempotency_key=self.store.state()["idempotency_key"],
            )
        async with asyncio.timeout(max(0.001, self.remaining())):
            result = await self.transport.request("POST" if submitting else "GET", url, **kwargs)
        self.transport.cache.clear()
        return result

    def pending(self, state, headers, reason):
        delay = min(self.request.max_poll_interval, self.request.poll_interval * 2 ** min(state["polls"], 10))
        delay *= 0.8 + random.random() * 0.2
        state.update(phase="polling", reason=reason, next_poll_at=max(retry_at(headers), time.time() + delay))

    def file_items(self, value, state, response_url, hf=False):
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list):
            raise ValueError("Export completion has no supported file manifest")
        if not value and not self.request.recipe.empty_is_valid:
            raise ValueError("Empty export requires an explicit empty-result contract")
        recipe = self.request.recipe
        for index, row in enumerate(value):
            url = row if isinstance(row, str) else pointer(row, recipe.file_url_path)
            if not isinstance(url, str) or not url:
                raise ValueError("Export file is missing its URL")
            url = normalize_url(url, response_url)
            provenance = {
                "export_job": state["job_id"],
                "status_url": state["status_url"],
                "index": index,
                "source_state": state["source_state"],
                "source_complete": state["source_complete"],
            }
            if hf:
                if (
                    not isinstance(row, dict)
                    or row.get("dataset") != state["snapshot"]["repo_id"]
                    or any(
                        not isinstance(row.get(k), str) or not row[k] for k in ("config", "split", "filename")
                    )
                ):
                    raise ValueError("Malformed converted-file identity")
                path = unquote(urlsplit(url).path)
                prefix = "/datasets/" + state["snapshot"]["repo_id"] + "/resolve/refs/convert/parquet/"
                if urlsplit(url).netloc != urlsplit(recipe.hf_hub_url).netloc or not path.startswith(prefix):
                    raise ValueError("Unexpected Hugging Face converted-file URL")
                relative = path[len(prefix) :]
                if any(p in {"", ".", ".."} for p in relative.split("/")):
                    raise ValueError("Invalid converted file path")
                url = (
                    recipe.hf_hub_url.rstrip("/")
                    + "/datasets/"
                    + state["snapshot"]["repo_id"]
                    + "/resolve/"
                    + state["snapshot"]["commit"]
                    + "/"
                    + quote(relative, safe="/")
                )
                provenance.update(
                    config=row.get("config"), split=row.get("split"), snapshot=state["snapshot"]
                )
            if not self.in_scope(url):
                raise ValueError("Export file URL is outside allowed hosts")

            def optional(path, default):
                return pointer(row, path, default) if isinstance(row, dict) else default

            yield FileItem(
                url=url,
                name=optional("/filename" if hf else recipe.file_name_path, ""),
                expected_size=optional(recipe.file_size_path, None),
                expected_sha256=optional(recipe.file_sha256_path, ""),
                provenance=provenance,
            )

    async def hf_manifest(self, data, state, response):
        if not isinstance(data, dict) or not all(
            k in data for k in ("parquet_files", "pending", "failed", "partial")
        ):
            raise ValueError("Unsupported Hugging Face conversion response")
        if (
            not all(isinstance(data[k], list) for k in ("parquet_files", "pending", "failed"))
            or type(data["partial"]) is not bool
        ):
            raise ValueError("Malformed Hugging Face conversion state")
        if data["pending"]:
            state["source_state"] = "pending"
            self.pending(state, response.headers, "conversion_pending")
            return None
        repo = parse_qs(urlsplit(self.request.recipe.url).query).get("dataset", [])
        from .hub import HubRequest

        if len(repo) != 1:
            raise ValueError("Hugging Face manifest requires exactly one dataset parameter")
        repo_id = HubRequest.valid_repo(repo[0])
        state.update(
            job_id=repo_id,
            source_state="partial" if data["partial"] or data["failed"] else "ready",
            source_complete=not data["partial"] and not data["failed"],
        )
        if not data["parquet_files"] and data["failed"]:
            state.update(phase="failed", reason="conversion_failed")
            return None
        # Pin replay to one converted-branch commit, not a moving branch URL.
        url = (
            self.request.recipe.hf_hub_url.rstrip("/")
            + "/api/datasets/"
            + repo_id
            + "/revision/refs%2Fconvert%2Fparquet?expand=sha"
        )
        meta = await self.observe(url)
        if meta.state != "accessible" or meta.status_code != 200:
            if meta.state in {"budget_exhausted", "network_error", "server_error", "rate_limited"}:
                raise ExportWait(meta.state, meta.headers)
            raise ValueError("Converted branch commit could not be resolved")
        metadata = decode(meta.body)
        commit = metadata.get("sha") if isinstance(metadata, dict) else None
        if not isinstance(commit, str) or not re.fullmatch(r"[a-f0-9]{40}", commit):
            raise ValueError("Unsupported converted branch commit")
        state["snapshot"] = {
            "repo_id": repo_id,
            "commit": commit,
            "consistency": "converted_branch_pinned; viewer_manifest_membership_not_atomic",
        }
        return self.file_items(data["parquet_files"], state, response.url, hf=True)

    async def poll(self, submitting=False):
        req, state = self.request, self.store.state()
        if submitting:
            state.update(phase="submitting", submit_attempts=state["submit_attempts"] + 1)
            with self.store.db:
                self.store.save(state, {"kind": "submission_intent", "attempt": state["submit_attempts"]})
        url = req.recipe.url if submitting else state["status_url"]
        try:
            response = await self.observe(url, submitting)
        except (ValueError, TimeoutError) as exc:
            state = self.store.state()
            state.update(
                phase="submission_uncertain" if submitting else "needs_attention", reason=type(exc).__name__
            )
            with self.store.db:
                self.store.save(state, {"kind": "request_error", "reason": str(exc)[:1000]})
            return
        state = self.store.state()
        state["polls"] += int(not submitting)
        self.polls += int(not submitting)
        event = {
            "kind": "submission_response" if submitting else "poll",
            "url": response.url,
            "status_code": response.status_code,
            "access_state": response.state,
            "headers": response.headers,
            "body_hash": response.content_hash,
        }
        try:
            if response.state != "accessible" or response.status_code not in (200, 201, 202, 303):
                state["failures"] += 1
                if submitting:
                    state.update(
                        phase="submission_uncertain",
                        reason="submission_outcome_unconfirmed",
                        next_poll_at=retry_at(response.headers),
                    )
                elif response.state in {"network_error", "server_error", "rate_limited", "budget_exhausted"}:
                    self.pending(state, response.headers, response.state)
                    if state["failures"] >= req.max_poll_failures:
                        state.update(phase="needs_attention", reason="poll_failure_limit")
                else:
                    state.update(phase="needs_attention", reason=response.state)
            else:
                state["failures"] = 0
                data = decode(response.body) if response.body.strip() else {}
                event["response"] = data
                if req.recipe.adapter == "huggingface_parquet":
                    items = await self.hf_manifest(data, state, response)
                else:
                    items = self.json_manifest(data, state, response, submitting)
                if items is not None:
                    with self.store.db:
                        self.store.manifest(state, items)
                        state.update(
                            phase="ready",
                            reason="" if state["source_complete"] else "server_result_is_partial",
                        )
                        self.store.save(state, event)
                    return
        except ExportWait as exc:
            self.pending(state, exc.headers, str(exc))
        except ValueError as exc:
            observed_polls = state["polls"]
            state = self.store.state()
            state["polls"] = max(state["polls"], observed_polls)
            state.update(
                phase="needs_attention" if not submitting else "submission_uncertain", reason=str(exc)[:300]
            )
            event["contract_error"] = str(exc)[:1000]
        with self.store.db:
            self.store.save(state, event)

    def json_manifest(self, data, state, response, submitting):
        recipe = self.request.recipe
        found_id = pointer(data, recipe.job_id_path, None)
        if found_id is not None:
            if not isinstance(found_id, (str, int)) or isinstance(found_id, bool) or len(str(found_id)) > 500:
                raise ValueError("Invalid export job identity")
            if state["job_id"] and state["job_id"] != str(found_id):
                raise ValueError("Export job identity changed")
            state["job_id"] = str(found_id)
        location = response.headers.get("location") or pointer(data, recipe.poll_url_path, "")
        if response.status_code == 303:
            if not location:
                raise ValueError("Export redirect has no result URL")
            state.update(source_state="ready", source_complete=True)
            return self.file_items(location, state, response.url)
        if not location and recipe.poll_url_template and state["job_id"]:
            location = recipe.poll_url_template.replace("{job_id}", quote(state["job_id"], safe=""))
        if location:
            if not isinstance(location, str):
                raise ValueError("Export status location must be a URL string")
            target = normalize_url(location, response.url)
            if not self.in_scope(target):
                raise ValueError("Export status location is outside scope")
            if (
                state["status_url"]
                and state["phase"] != "new"
                and not submitting
                and target != state["status_url"]
            ):
                raise ValueError("Established export status location changed")
            state["status_url"] = target
        status = pointer(data, recipe.status_path, None)
        if status in recipe.ready_values:
            state.update(source_state=status, source_complete=True)
            return self.file_items(pointer(data, recipe.files_path, MISSING), state, response.url)
        if status in recipe.failed_values:
            state.update(source_state=status, source_complete=False)
            partial = pointer(data, recipe.partial_files_path, None)
            if partial:
                return self.file_items(partial, state, response.url)
            state.update(phase="failed", reason="remote_export_failed")
            return None
        if status not in recipe.pending_values and not (
            response.status_code in (201, 202) and status is None
        ):
            raise ValueError("Unknown export state; an explicit matching contract is required")
        state["source_state"] = status or "pending"
        if not state["status_url"]:
            state.update(
                phase="needs_status", reason="Attach the server job status URL; submission will not repeat"
            )
            return None
        self.pending(state, response.headers, "remote_export_pending")
        return None

    async def acquire_files(self):
        await self.close_transport()  # Release the profile before its downloader obtains a lease.
        state = self.store.state()
        if not self.request.download_files or not state["files"]:
            return
        remaining = self.remaining()
        if (
            remaining < 0.1
            or self.requests >= self.request.max_requests
            or self.received >= self.request.max_total_bytes
        ):
            return
        manifest = self.store.exports()["manifest"]["path"]
        values = {k: getattr(self.request, k) for k in FileBatchOptions.model_fields}
        values.update(
            max_requests=self.request.max_requests - self.requests,
            max_total_bytes=self.request.max_total_bytes - self.received,
            max_seconds=remaining,
        )
        self.download_result = await download_batch(
            manifest,
            self.directory / "downloads",
            FileBatchOptions(**values),
            client=self.client,
            initial_access=state["access"],
        )
        self.requests += self.download_result["requests_this_run"]
        self.received += self.download_result["body_bytes_received_this_run"]
        with self.store.db:
            state = self.store.state()
            state["access"].update(self.download_result["access"]["origin_states"])
            state["phase"] = "complete" if self.download_result["accepted"] else "ready"
            self.store.save(state)

    def report(self):
        state = self.store.state()
        files_acquired = (
            bool(self.download_result and self.download_result["accepted"])
            or state["files"] == 0
            and state["phase"] in {"ready", "complete"}
        )
        ready = state["phase"] in {"ready", "complete"}
        accepted = ready and state["source_complete"] and (files_acquired or not self.request.download_files)
        report = {
            "schema_version": 1,
            "accepted": accepted,
            "status": "complete" if accepted else "partial",
            "phase": state["phase"],
            "reason": state["reason"],
            "job_id": state["job_id"],
            "status_url": safe_url(state["status_url"]),
            "source_state": state["source_state"],
            "source_complete": state["source_complete"],
            "manifest_ready": ready,
            "files_acquired": files_acquired,
            "files": state["files"],
            "polls": state["polls"],
            "polls_this_run": self.polls,
            "requests_this_run": self.requests,
            "body_bytes_received_this_run": self.received,
            "next_poll_at": state["next_poll_at"],
            "submission_attempts": state["submit_attempts"],
            "coverage": "declared_export_result; source completeness remains the remote job contract",
            "snapshot": state["snapshot"],
            "access": {"origin_states": state["access"]},
            "downloads": self.download_result,
            "artifacts": self.store.exports(),
            "limitations": [
                "A completed export and matching file checksums do not prove complete or transactionally consistent source records.",
                "Ambiguous non-idempotent submission outcomes require attaching the existing status URL; no automatic new export.",
                "Expired result URLs require a new verified result manifest; this job does not silently refresh or resubmit them.",
            ],
        }
        no_symlink(self.directory / "export-report.json")
        atomic_write(self.directory / "export-report.json", json.dumps(clean(report), indent=2))
        return clean(report)

    async def run(self):
        self.directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        no_symlink(self.directory)
        no_symlink(self.directory / "export.lock")
        lock = FileLock(self.directory / "export.lock")
        try:
            lock.acquire(timeout=0)
        except LockTimeout:
            raise ValueError("Export job is already locked") from None
        try:
            if not (self.directory / "export.sqlite3").exists() and any(
                p.name != "export.lock" for p in self.directory.iterdir()
            ):
                raise ValueError("New export job requires an empty output directory")
            self.store = ExportStore(self.directory, self.request)
            self.initialize()
            state = self.store.state()
            if state["phase"] == "submitting":
                with self.store.db:
                    state.update(phase="submission_uncertain", reason="interrupted_submission")
                    self.store.save(state)
            retry_submit = (
                state["phase"] == "submission_uncertain"
                and self.request.recipe.submission
                and self.request.recipe.submission.idempotency_header
            )
            if (
                (state["phase"] == "new" and self.request.recipe.submission or retry_submit)
                and state["submit_attempts"] < self.request.max_poll_failures
                and state["next_poll_at"] <= time.time()
            ):
                await self.poll(submitting=True)
            while self.polls < self.request.max_polls_per_run:
                state = self.store.state()
                if state["phase"] not in {"new", "polling"} or state["next_poll_at"] > time.time():
                    break
                if (
                    state["polls"] >= self.request.max_polls
                    or state["failures"] >= self.request.max_poll_failures
                    or self.remaining() <= 0
                    or self.transport
                    and (
                        self.transport.requests >= self.transport.policy.max_requests
                        or self.transport.bytes >= self.transport.policy.max_total_bytes
                    )
                ):
                    break
                await self.poll()
            if self.store.state()["phase"] in {"ready", "complete"}:
                await self.acquire_files()
            await self.close_transport()
            return self.report()
        finally:
            if self.transport:
                await self.close_transport()
            if self.store:
                self.store.close()
            lock.release()


async def harvest_export(request: ExportRequest, output_dir, *, client=None, initial_access=None):
    return await ExportJob(request, output_dir, client=client, initial_access=initial_access).run()
