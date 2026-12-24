"""Page-atomic API jobs with bounded memory and full, reproducible JSONL exports."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl, urlsplit

from filelock import FileLock, Timeout as LockTimeout
from pydantic import Field

from .access import REPAIR
from .artifacts import atomic_write
from .collection_integrity import validate_local
from .discovery import Discovery, WRITE
from .harvesting.checkpoint import expected_count, validate_state
from .harvesting.planning import first_page_plan, next_page
from .harvesting.store import JobStore, sha
from .models import DiscoveryRequest, Model
from .recipes import (
    CollectionRecipe,
    canonical,
    extract_rows,
    initial_body,
    metadata,
    pointer,
    pointer_set,
    request_identity,
    resolved_body,
    validate_body,
)
from .sessions import PrepareSessionRequest
from .transport import Transport
from .urls import clean, digest, safe_url


class HarvestOptions(Model):
    browser: Literal["auto", "obscura", "chromium"] = "auto"
    arcgis_partition_size: int = Field(default=10_000, ge=1, le=100_000)
    max_inventory_ids: int = Field(default=10_000_000, ge=1, le=1_000_000_000)
    requests_dir: str | None = Field(default=None, max_length=4000)
    access_profile: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
    profiles_dir: str | None = Field(default=None, max_length=4000)
    allowed_hosts: list[str] = Field(default_factory=list, max_length=30)
    allow_private: bool = False
    respect_robots: bool = True
    max_pages: int = Field(default=1000, ge=1, le=100_000)
    max_requests: int = Field(default=3000, ge=1, le=1_000_000)
    max_records: int = Field(default=1_000_000, ge=1, le=1_000_000_000)
    max_output_bytes: int = Field(default=10 * 1024**3, ge=1, le=10 * 1024**4)
    max_response_bytes: int = Field(default=5_000_000, ge=1024, le=20_000_000)
    max_total_bytes: int = Field(default=1024**3, ge=1024, le=10 * 1024**4)
    max_seconds: float = Field(default=300, ge=0.1, le=86400)
    max_validation_seconds: float = Field(default=600, ge=0.01, le=86400)
    timeout: float = Field(default=15, ge=0.1, le=60)
    delay: float = Field(default=0.1, ge=0, le=30)
    max_page_failures: int = Field(default=5, ge=1, le=100)
    retry_failed: bool = False
    session_repair: PrepareSessionRequest | None = None
    max_session_repairs: int = Field(default=1, ge=0, le=3)


class HarvestRequest(HarvestOptions):
    recipe: CollectionRecipe


class CollectionPolicy(DiscoveryRequest):
    # Responses remain bounded; the collector discards each response after its page commits.
    max_requests: int = Field(default=3000, ge=1, le=1_000_000)
    max_total_bytes: int = Field(default=1024**3, ge=1024, le=10 * 1024**4)


class CollectionTransport(Transport):
    def in_scope(self, url):
        return super().in_scope(url) and not WRITE.search(url)


class Collector:
    native_spec = None

    def __init__(self, request: HarvestRequest, directory: Path, *, client=None):
        self.request = request
        self.directory = directory.expanduser().absolute()
        self.store = None
        self.template = resolved_body(request.recipe, request.requests_dir)
        policy = CollectionPolicy(
            access_profile=request.access_profile,
            profiles_dir=request.profiles_dir,
            url=request.recipe.url,
            allowed_hosts=request.allowed_hosts,
            allow_private=request.allow_private,
            respect_robots=request.respect_robots,
            timeout=request.timeout,
            delay=request.delay,
            max_requests=request.max_requests,
            max_response_bytes=request.max_response_bytes,
            max_total_bytes=request.max_total_bytes,
        )
        from .collection_replay import collection_transport

        self.transport = collection_transport(policy, CollectionTransport, client)
        self.robots = (
            None
            if getattr(self.transport, "local_only", False)
            else Discovery(policy, transport=self.transport)
        )
        self.pages_this_run = 0
        self.started = time.monotonic()

    def register_native(self, url, body=None, *, phase):
        if self.transport.native:
            self.transport.native.register(url, "POST" if body is not None else "GET", body, phase=phase)
        return url

    def configure_access(self):
        if self.native_spec:
            from .native_access import configure_native

            configure_native(self.transport, **self.native_spec)

    async def fetch(self, url, body=None):
        if not self.transport.in_scope(url) or not await self.transport.public_address(url):
            raise ValueError("continuation_out_of_scope_or_private")
        if not self.transport.access_gate(
            url,
            "POST" if body is not None else "GET",
            body,
            "form" if body is not None and self.request.recipe.body_encoding == "form" else None,
        ) and not await self.robots.robots_allowed(url):
            raise ValueError("robots_disallow_or_unavailable")
        observation = await self.observe(url, body)
        self.transport.cache.clear()  # Discovery caches bodies; a collection must not retain every page.
        if observation.state != "accessible" or not (
            observation.status_code and 200 <= observation.status_code < 300
        ):
            retries = self.store.state["failure_count"] + int(observation.state not in REPAIR)
            cooldown = max(self.transport.next_request.values(), default=time.monotonic()) - time.monotonic()
            status = "failed" if retries >= self.request.max_page_failures else "partial"
            self.store.fail(
                url,
                status,
                "fetch:" + observation.state,
                failure_count=retries,
                retry_after_at=time.time() + max(0, cooldown),
            )
            return None
        return observation

    async def observe(self, url, body=None):
        if self.request.recipe.method == "POST":
            validate_body(url, body, self.request.recipe.read_only, self.request.recipe.body_encoding)
            return await self.transport.request(
                "POST",
                url,
                json_body=body,
                body_encoding="form" if self.request.recipe.body_encoding == "form" else None,
                read_only=True,
                access_binding=self.request.recipe.access_binding,
            )
        return await self.transport.request(
            "GET", url, refresh=True, access_binding=self.request.recipe.access_binding
        )

    @staticmethod
    def decode(observation):
        def pairs(items):
            result = {}
            for key, value in items:
                if key in result:
                    raise ValueError("duplicate_json_object_key")
                result[key] = value
            return result

        def invalid_constant(_):
            raise ValueError("nonfinite_json_number")

        try:
            data = json.loads(observation.body, object_pairs_hook=pairs, parse_constant=invalid_constant)
        except (ValueError, RecursionError) as exc:
            raise ValueError("invalid_json_response") from exc
        if isinstance(data, dict) and (data.get("error") or data.get("errors")):
            raise ValueError("api_error_envelope")
        return data

    def check_filters(self, target, plan):
        ignored = {plan["page_param"], plan["cursor_param"]}
        original = [
            (k, v)
            for k, v in parse_qsl(urlsplit(plan["url"]).query, keep_blank_values=True)
            if k not in ignored
        ]
        actual = parse_qsl(urlsplit(target).query, keep_blank_values=True)
        for key in {k for k, _ in original}:
            if [v for k, v in original if k == key] != [v for k, v in actual if k == key]:
                raise ValueError("continuation_changed_filters:" + key)

    def check_body(self, body, plan):
        if self.template is None:
            return
        original = initial_body(plan, self.template)
        actual = body
        for name in ("cursor_body_path", "page_body_path"):
            if plan[name]:
                original = pointer_set(original, plan[name], None)
                actual = pointer_set(actual, plan[name], None)
        if canonical(original) != canonical(actual):
            raise ValueError("continuation_changed_body_filters")

    def check_metadata(self, meta):
        state = self.store.state
        if state["source_total"] is not None and meta["total"] != state["source_total"]:
            raise ValueError("source_total_changed")
        if state["snapshot_initialized"] and meta["snapshot"] != state["snapshot"]:
            raise ValueError("snapshot_marker_changed")

    @staticmethod
    def continuation_hash(plan, url, body):
        # POST filters are checked separately against the original request template.
        position = [
            pointer(body, plan[field], None)
            for field in ("cursor_body_path", "page_body_path")
            if plan.get(field)
        ]
        return sha(canonical([plan, url, position]))

    def validate_checkpoint(self):
        state = self.store.state
        validate_state(state)
        plan = state["plan"]
        url = state["next_url"]
        # Older jobs have no continuation receipt. New ones commit it with the page.
        saved = self.store.get("continuation_hash")
        if saved is not None and saved != self.continuation_hash(plan, url, state.get("next_body")):
            raise ValueError("Collection checkpoint continuation changed")
        if state.get("page_count"):
            self.store.validate_anchor()
        # A crash can leave the replaceable export several transactions behind SQLite.
        validate_local(self.store, verify_export=False, key_paths=plan["key_paths"])

    async def collect(self):
        state = self.store.state
        if state["page_count"]:
            anchor = self.store.get("anchor")
            self.check_body(anchor.get("body"), state["plan"])
            observation = await self.fetch(anchor["url"], anchor.get("body"))
            if observation is None:
                return
            data = self.decode(observation)
            self.check_filters(observation.url, state["plan"])
            if (
                sha(canonical(extract_rows(state["plan"], data))) != anchor["rows_hash"]
                or metadata(state["plan"], data) != anchor["metadata"]
            ):
                raise ValueError("source_anchor_changed_since_checkpoint")
            self.store.update(resume_anchor_checks=state["resume_anchor_checks"] + 1)
        while self.pages_this_run < self.request.max_pages:
            state = self.store.state
            url = state["next_url"]
            body = state.get("next_body")
            if url is None:
                return
            self.check_body(body, state["plan"])
            identity = request_identity(url, body)
            if self.store.has_request(identity):
                raise ValueError("pagination_url_loop")
            observation = await self.fetch(url, body)
            if observation is None:
                return
            data = self.decode(observation)
            plan = state["plan"]
            if not state["page_count"]:
                plan, restart = first_page_plan(plan, data, observation.headers, body, self.template)
                if restart:
                    self.store.update(plan=plan, **restart)
                    continue
            self.check_filters(observation.url, plan)
            rows = extract_rows(plan, data)
            meta = metadata(plan, data)
            self.check_metadata(meta)
            if (
                plan["expected_count"] is not None
                and meta["total"] is not None
                and plan["expected_count"] != meta["total"]
            ):
                raise ValueError("expected_count_disagrees_with_source_total")
            if rows and not plan["key_paths"] and self.store.has_page_rows(rows):
                raise ValueError("repeated_page_without_stable_record_keys")
            new, duplicates = self.store.prepare_records(rows, plan, identity)
            if rows and not new:
                raise ValueError("pagination_no_new_records")
            if self.store.state["row_count"] + len(new) > self.request.max_records:
                self.store.update(status="partial", reason="record_budget_exhausted")
                return
            size = sum(len(body.encode()) + 1 for body, _ in new.values())
            if state["records_bytes"] + size > self.request.max_output_bytes:
                self.store.update(status="partial", reason="output_byte_budget_exhausted")
                return
            next_url, next_body, terminal = next_page(
                plan, data, observation, body, len(rows), meta, collected=state["row_count"] + len(new)
            )
            if next_url:
                if not self.transport.in_scope(next_url):
                    raise ValueError("continuation_out_of_scope")
                self.check_filters(next_url, plan)
                self.check_body(next_body, plan)
            self.store.commit_page(
                url,
                observation,
                rows,
                plan,
                next_url,
                terminal,
                meta,
                new,
                duplicates,
                body=body,
                next_body=next_body,
                checkpoint=lambda db: self.store.set(
                    "continuation_hash", self.continuation_hash(plan, next_url, next_body)
                ),
            )
            self.pages_this_run += 1
            if next_url is None:
                return
        self.store.update(status="partial", reason="page_budget_exhausted")

    def report(self):
        artifact = self.store.export()
        state = self.store.state
        plan = state["plan"]
        expected = expected_count(state)
        coverage = (
            "expected_count_matched"
            if state["status"] == "complete" and expected is not None
            else "single_response_only"
            if plan["pagination"] == "single"
            else "pagination_exhausted_unverified"
            if state["status"] == "complete"
            else "partial"
        )
        report = {
            "schema_version": 1,
            "job_id": digest(str(self.directory) + state["recipe_hash"]),
            "status": state["status"],
            "reason": state["reason"],
            "recipe": clean(plan),
            "records": state["row_count"],
            "pages": state["page_count"],
            "duplicates": state["duplicates"],
            "expected_count": expected,
            "source_total": state["source_total"],
            "coverage": coverage,
            "snapshot_consistency": (
                "source_changed"
                if state["reason"]
                in (
                    "snapshot_marker_changed",
                    "source_anchor_changed_since_checkpoint",
                    "source_total_changed",
                    "record_changed_between_pages",
                )
                else "observed_marker_consistent"
                if plan["snapshot_path"] and state["page_count"]
                else "unverified"
            ),
            "deduplication": "record_key"
            if plan["key_paths"]
            else "page_position_identical_values_preserved",
            "terminal_reason": state["terminal_reason"],
            "next_url": safe_url(state["next_url"]) if state["next_url"] else None,
            "resume_anchor_checks": state["resume_anchor_checks"],
            "retry_after_at": state["retry_after_at"],
            "pages_this_run": self.pages_this_run,
            "metrics": self.transport.stats(),
            "elapsed_seconds": round(time.monotonic() - self.started, 3),
            "artifacts": {
                "dataset": artifact,
                "database": str(self.store.path),
                "report": str(self.directory / "job.json"),
            },
            "recent_failures": self.store.recent_failures(),
            "limitations": [
                "Count equality and pagination termination do not prove a consistent source snapshot.",
                "This job collects the selected recipe and filters, not every resource on a site.",
            ],
        }
        atomic_write(self.directory / "job.json", json.dumps(report, indent=2))
        return report

    async def run(self):
        from .collection_replay import EXPIRED

        local_only = getattr(self.transport, "local_only", False)
        if local_only and not (self.directory / "job.sqlite3").exists():
            raise ValueError(EXPIRED)
        self.configure_access()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = self.directory / "job.lock"
        if lock_path.is_symlink():
            raise ValueError("Job lock cannot be a symbolic link")
        lock = FileLock(lock_path, timeout=0)
        try:
            lock.acquire()
        except LockTimeout:
            return {"status": "busy", "reason": "Another process owns this collection job"}
        try:
            self.store = JobStore(
                self.directory,
                self.request.recipe,
                self.template,
                validation_deadline=self.started + self.request.max_validation_seconds
                if local_only
                else None,
            )
            # Native adapters maintain their own pagination and checkpoint formats.
            if type(self) is Collector and not local_only:
                self.validate_checkpoint()
            state = self.store.state
            identity = self.transport.profile.data["id"] if self.transport.profile else None
            if "access_identity" not in state and not state["page_count"]:
                self.store.update(access_identity=identity)
            elif state.get("access_identity") != identity:
                raise ValueError("Access profile identity changed; choose a new collection directory")
            if state["status"] in ("complete", "incomplete") or (
                state["status"] == "failed" and not self.request.retry_failed
            ):
                if local_only:
                    try:
                        validate_local(self.store)
                        return self.report()
                    except sqlite3.Error:
                        self.store.tick()
                        raise
                return self.report()
            if local_only:
                raise ValueError(EXPIRED)
            native_hash = self.transport.native.contract if self.transport.native else None
            saved_native = self.store.get("native_access_contract")
            if saved_native is not None and saved_native != native_hash:
                raise ValueError("Native access contract changed; choose a new collection directory")
            if native_hash and saved_native is None:
                if state["page_count"]:
                    raise ValueError("Native access migration requires a new collection directory")
                with self.store.db:
                    self.store.set("native_access_contract", native_hash)
            if state["retry_after_at"] > time.time():
                self.store.update(status="partial", reason="retry_after_not_elapsed")
                return self.report()
            if self.request.retry_failed:
                self.store.update(status="partial", failure_count=0)
            try:
                async with asyncio.timeout(self.request.max_seconds):
                    await self.collect()
            except TimeoutError:
                self.store.update(status="partial", reason="run_time_budget_exhausted")
            except asyncio.CancelledError:
                self.store.update(status="partial", reason="interrupted")
                raise
            except ValueError as exc:
                self.store.fail(self.store.state["next_url"] or self.request.recipe.url, "failed", str(exc))
            except sqlite3.Error as exc:
                self.store.fail(
                    self.store.state["next_url"] or self.request.recipe.url,
                    "failed",
                    "database:" + type(exc).__name__,
                )
            return self.report()
        finally:
            if self.store:
                self.store.db.close()
            lock.release()


async def harvest(request: HarvestRequest, directory: Path, *, client=None, initial_access=None):
    if request.session_repair is not None:
        from .session_repair import harvest_with_repair

        return await harvest_with_repair(request, directory, client=client, initial_access=initial_access)
    return await harvest_once(request, directory, client=client, initial_access=initial_access)


async def harvest_once(request: HarvestRequest, directory: Path, *, client=None, initial_access=None):
    from .arcgis_spec import is_layer
    from .socrata_spec import endpoint
    from .tableau_spec import is_view

    worker_type = Collector
    if request.recipe.adapter == "arcgis" or (
        request.recipe.adapter == "auto"
        and (request.recipe.method == "GET" or request.recipe.body_encoding == "form")
        and is_layer(request.recipe.url)
    ):
        from .arcgis import ArcGISCollector

        worker_type = ArcGISCollector
    elif request.recipe.adapter == "socrata" or (
        request.recipe.adapter == "auto" and endpoint(request.recipe.url)
    ):
        from .socrata import SocrataCollector

        worker_type = SocrataCollector
    elif request.recipe.adapter == "tableau" or (
        request.recipe.adapter == "auto" and is_view(request.recipe.url)
    ):
        from .tableau import TableauCollector

        worker_type = TableauCollector
    worker = worker_type(request, directory, client=client)
    try:
        if initial_access:
            worker.transport.access.states = {**worker.transport.access.states, **initial_access}
        return await worker.run()
    finally:
        await worker.transport.close()
