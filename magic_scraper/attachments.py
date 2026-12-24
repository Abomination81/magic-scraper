"""ArcGIS record-to-attachment acquisition with two inventories and durable files."""

import asyncio
import json
import re
import time
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from urllib.parse import urlsplit

from filelock import FileLock, Timeout as LockTimeout
from pydantic import Field, model_serializer, model_validator

from .arcgis import integer
from .arcgis_access import ArcGISAssociatedAccess, collected_source, issue_attachment
from .attachment_bulk_spec import (
    AttachmentInventoryOptions,
    BulkInventoryStop,
    normalize_info,
    omit_inventory_defaults,
)
from .artifacts import atomic_write
from .batch import no_symlink
from .batch_spec import digest
from .dataset_source import DatasetInput, DatasetSource, decode
from .discovery import Discovery
from .file_batch import (
    FileBatchOptions,
    FileItem,
    FileStore,
    download_batch,
    export_jsonl,
    profile_state,
    repaired_states,
)
from .models import DiscoveryRequest, utcnow
from .recipes import canonical
from .related_source import verify_inventory
from .sessions import PrepareSessionRequest, ProfileLease
from .transport import Transport
from .urls import clean, normalize_url


class AttachmentRequest(FileBatchOptions, AttachmentInventoryOptions):
    source_kind: Literal["collection", "relations"] = "collection"
    layer_url: str = Field(default="", max_length=4000)
    token_transport: Literal["header", "query"] = "header"
    session_repair: PrepareSessionRequest | None = None
    max_session_repairs: int = Field(default=1, ge=0, le=3)
    source_dir: str = Field(min_length=1, max_length=4000)
    max_features_per_run: int = Field(default=1000, ge=1, le=1_000_000)
    max_attachments_per_feature: int = Field(default=10_000, ge=1, le=1_000_000)
    max_response_bytes: int = Field(default=2_000_000, ge=1024, le=20_000_000)
    max_source_bytes: int = Field(default=20 * 1024**3, ge=1, le=10 * 1024**4)
    max_record_bytes: int = Field(default=2_000_000, ge=128, le=20_000_000)

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        if self.source_kind == "collection":
            value.pop("source_kind", None)
        if not self.layer_url:
            value.pop("layer_url", None)
        if self.token_transport == "header":
            value.pop("token_transport", None)
        if self.session_repair is None:
            value.pop("session_repair", None)
            if self.max_session_repairs == 1:
                value.pop("max_session_repairs", None)
        return omit_inventory_defaults(value, self)

    @model_validator(mode="after")
    def selected_source(self):
        if (self.source_kind == "relations") != bool(self.layer_url):
            raise ValueError(
                "A graph attachment source needs a selected layer_url; collections derive their layer"
            )
        if self.layer_url:
            self.layer_url = normalize_url(self.layer_url)
        return self


class AttachmentStop(Exception):
    pass


class AttachmentJob:
    def __init__(self, request, output, *, client=None, initial_access=None):
        self.request, self.directory, self.client = request, Path(output).expanduser().absolute(), client
        self.store = self.source = self.transport = None
        self.requests = self.received = self.feature_calls = 0
        self.files_attempted = 0
        self.started = time.monotonic()
        self.reason = ""
        self.files_verified = False
        self.initial_access = initial_access or {}
        self.native_source = self.issuer = None
        self.graph = None
        self.bulk = None
        self.native_phases = {}

    def prepare_source(self, stack):
        req = self.request
        if req.source_kind == "relations":
            from .attachment_graph import AttachmentGraph

            self.graph = graph = AttachmentGraph(req, stack)
            self.source, self.snapshot, self.spec, self.layer = (
                graph.source,
                graph.snapshot,
                graph.spec,
                graph.layer,
            )
            self.native_source = graph.native_source
            return
        limits = SimpleNamespace(
            max_input_bytes=req.max_source_bytes,
            max_record_bytes=req.max_record_bytes,
            max_validation_seconds=req.max_validation_seconds,
        )
        self.source = source = DatasetSource(DatasetInput(path=req.source_dir, kind="collection"), limits)
        stack.callback(source.close)
        no_symlink(source.lock_path)
        stack.enter_context(FileLock(source.lock_path, timeout=0))
        source.prepare()
        if source.adapter != "arcgis" or source.evidence["completion"] != "complete":
            raise ValueError("Attachment inventory requires a completed, reconciled ArcGIS collection")
        self.snapshot = source.snapshot()
        self.spec = source.meta("arcgis")
        self.layer = normalize_url(source.report["adapter"]["layer_url"]).rstrip("/")
        if not re.search(r"/FeatureServer/\d+$", self.layer, re.I) or urlsplit(self.layer).query:
            raise ValueError("Attachment acquisition currently supports FeatureServer layers")
        from .arcgis_spec import source_parameters

        params = source_parameters(source)
        if (
            self.spec.get("historic_moment") is not None
            or params.get("historicmoment")
            or params.get("gdbversion")
        ):
            raise ValueError("Historical/versioned attachment bytes need a separate supported contract")
        if any("[REDACTED]" in v for v in params.values()):
            raise ValueError(
                "Source uses redacted query credentials; use a profile-authenticated source collection"
            )
        verify_inventory(source, self.snapshot, self.spec, req.max_validation_seconds)
        self.native_source = collected_source(source, req)

    def selected_features(self):
        if self.graph:
            return self.graph.features()
        return self.source.db.execute(
            "SELECT oid,record_key FROM arcgis_ids WHERE phase='initial' ORDER BY oid"
        )

    def initialize(self):
        store, db = self.store, self.store.db
        db.executescript("""
          CREATE TABLE IF NOT EXISTS features(oid INTEGER PRIMARY KEY,record_key TEXT NOT NULL,
            body TEXT,body_hash TEXT,verified INTEGER NOT NULL DEFAULT 0);
        """)
        identity, revision, access, policy = profile_state(self.request, with_policy=True)
        contract = {
            "schema_version": 1,
            "layer": self.layer,
            "source": self.snapshot,
            "initial_id_hash": self.spec["initial_id_hash"],
            "access_identity": identity,
            "allow_html": self.request.allow_html,
        }
        if self.native_source:
            contract.update(
                native_source=self.native_source.model_dump(), token_transport=self.request.token_transport
            )
        if self.graph:
            contract["graph_scope"] = self.graph.scope.model_dump()
        if self.request.inventory_strategy != "per_feature":
            contract["inventory_strategy"] = self.request.inventory_strategy
        saved = store.get("contract")
        if saved and saved != contract:
            raise ValueError("Attachment source or access identity changed; choose a new output directory")
        with db:
            if saved is None:
                db.executemany(
                    "INSERT INTO features(oid,record_key) VALUES (?,?)",
                    self.selected_features(),
                )
                store.set("contract", contract)
                store.set("phase", "inventory")
            expected = iter(self.selected_features())
            for oid, key, body, body_hash in db.execute(
                "SELECT oid,record_key,body,body_hash FROM features ORDER BY oid"
            ):
                if next(expected, None) != (oid, key) or body is not None and digest(body) != body_hash:
                    raise ValueError("Attachment feature checkpoint changed")
            if next(expected, None) is not None:
                raise ValueError("Attachment feature checkpoint is incomplete")
            states = store.get("access", {})
            if saved is None or revision != store.get("profile_revision"):
                states = {**states, **access}
            states = {**states, **self.initial_access}
            if policy != "scoped" and (
                self.request.retry_failed or saved and revision != store.get("profile_revision")
            ):
                states = repaired_states(states)
            store.set("access", states)
            store.set("profile_revision", revision)
        if self.request.inventory_strategy != "per_feature":
            from .attachment_bulk import BulkInventory

            self.bulk = BulkInventory(self)

    async def start_transport(self):
        if self.transport:
            return
        req = self.request
        policy = DiscoveryRequest(
            url=self.layer,
            **{
                k: getattr(req, k)
                for k in (
                    "access_profile",
                    "profiles_dir",
                    "allowed_hosts",
                    "allow_private",
                    "respect_robots",
                    "delay",
                )
            },
            timeout=min(req.timeout, 60),
            max_requests=min(req.max_requests, 5000),
            max_response_bytes=req.max_response_bytes,
            max_total_bytes=min(max(1024, req.max_total_bytes - self.received), 200_000_000),
        )
        # The parent request provides larger validated aggregate bounds than discovery's defaults.
        policy.max_requests = req.max_requests - self.requests
        policy.max_total_bytes = req.max_total_bytes - self.received
        self.transport = Transport(policy, client=self.client)
        if self.native_source:
            try:
                self.transport.native = ArcGISAssociatedAccess(
                    self.transport.profile, self.native_source, "attachments", req.token_transport
                )
                if self.graph:
                    self.transport.native.layers.add(self.layer)
            except BaseException:
                await self.close_transport()
                raise
        self.transport.access.states.update(self.store.get("access", {}))
        self.robots = Discovery(policy, transport=self.transport)

    async def close_transport(self):
        if self.transport:
            t, self.transport = self.transport, None
            try:
                await t.close()
            finally:
                if t.native:
                    for key, value in t.native.attempts.items():
                        self.native_phases[key] = self.native_phases.get(key, 0) + value
                self.requests += t.requests
                self.received += t.bytes
                with self.store.db:
                    self.store.set("access", t.access.states)
                    self.store.set("profile_revision", t.profile.data["revision"] if t.profile else None)

    def remaining(self):
        return self.request.max_seconds - (time.monotonic() - self.started)

    async def fetch(self, url, *, pagination=False):
        t = self.transport
        blocked = t.access_gate(url)
        if blocked:
            raise AttachmentStop("fetch:" + blocked)
        if (
            self.remaining() < 0.1
            or self.requests + t.requests >= self.request.max_requests
            or self.received + t.bytes >= self.request.max_total_bytes
        ):
            raise AttachmentStop("request_byte_or_time_budget_exhausted")
        async with asyncio.timeout(self.remaining()):
            if not await self.robots.robots_allowed(url):
                raise AttachmentStop("robots_disallow_or_unavailable")
            observation = await t.get(url, refresh=True)
        if observation.status_code in (498, 499):
            t.access.observe(url, "authentication_required", operation=t.operation_key(url))
            raise AttachmentStop(
                "fetch:authentication_required" if t.native else "arcgis_authentication_required"
            )
        if observation.truncated:
            raise AttachmentStop("attachment_response_body_truncated")
        if observation.state != "accessible":
            raise AttachmentStop("fetch:" + observation.state)
        if observation.redirects:
            raise AttachmentStop("attachment_endpoint_redirect_requires_new_source")
        data = decode(observation.body)
        if (
            isinstance(data, dict)
            and isinstance(data.get("error"), dict)
            and data["error"].get("code") in (498, 499)
        ):
            t.access.observe(url, "authentication_required", operation=t.operation_key(url))
            raise AttachmentStop(
                "fetch:authentication_required" if t.native else "arcgis_authentication_required"
            )
        if not isinstance(data, dict) or "error" in data:
            raise AttachmentStop("arcgis_error_or_nonobject_response")
        if data.get("exceededTransferLimit") and not pagination:
            raise AttachmentStop("attachment_inventory_truncated")
        return data

    async def metadata(self):
        url = self.transport.native.metadata(self.layer) if self.transport.native else self.layer + "?f=json"
        data = await self.fetch(url)
        if self.graph:
            from .related_spec import layer_contract

            if layer_contract(data, 10000, attachments=True) != self.graph.layer_spec:
                with self.store.db:
                    self.store.set("phase", "source_changed")
                raise AttachmentStop("graph_attachment_layer_metadata_changed")
        if type(data.get("hasAttachments")) is not bool or data.get("objectIdField") != self.spec["oid"]:
            raise AttachmentStop("attachment_layer_contract_missing_or_changed")
        contract = {"hasAttachments": data["hasAttachments"], "objectIdField": data["objectIdField"]}
        old = self.store.get("layer_contract")
        if old is not None and old != contract:
            with self.store.db:
                self.store.set("phase", "source_changed")
            raise AttachmentStop("attachment_layer_contract_changed")
        with self.store.db:
            self.store.set("layer_contract", contract)
        if self.bulk:
            self.bulk.observe_metadata(data)
        return contract["hasAttachments"]

    def attachment_list_url(self, oid):
        return (
            self.transport.native.attachment_list(
                oid,
                lambda value: bool(
                    self.store.db.execute("SELECT 1 FROM features WHERE oid=?", (value,)).fetchone()
                ),
                layer=self.layer,
            )
            if self.transport.native
            else f"{self.layer}/{oid}/attachments?f=json"
        )

    async def inventory(self, verify=False):
        if self.feature_calls >= self.request.max_features_per_run:
            raise AttachmentStop("feature_inventory_budget_exhausted")
        await self.start_transport()
        attached = await self.metadata()
        if self.bulk and self.bulk.layer["mode"] == "bulk":
            await self.bulk.inventory(verify)
            return
        condition = "verified=0" if verify else "body IS NULL"
        for oid, old, old_hash in self.store.db.execute(
            "SELECT oid,body,body_hash FROM features WHERE " + condition + " ORDER BY oid"
        ):
            if self.feature_calls >= self.request.max_features_per_run:
                raise AttachmentStop("feature_inventory_budget_exhausted")
            self.feature_calls += 1
            url = self.attachment_list_url(oid) if attached else ""
            data = await self.fetch(url) if attached else {"attachmentInfos": []}
            infos = data.get("attachmentInfos")
            if not isinstance(infos, list) or len(infos) > self.request.max_attachments_per_feature:
                raise AttachmentStop("attachment_inventory_missing_or_over_bound")
            if self.bulk:
                infos = [normalize_info(info, self.bulk.layer["aliases"]) for info in infos]
            ids = set()
            for info in infos:
                if not isinstance(info, dict):
                    raise AttachmentStop("attachment_info_malformed")
                aid = integer(info.get("id"))
                if aid < 0 or aid in ids or type(info.get("size")) is not int or info["size"] < 0:
                    raise AttachmentStop("attachment_id_or_size_invalid")
                ids.add(aid)
                # Validate every executable entry before sealing any inventory.
                self.item(oid, info)
            body = canonical(sorted(infos, key=lambda x: x["id"]))
            with self.store.db:
                if verify:
                    if body != old or digest(body) != old_hash:
                        self.store.set("phase", "source_changed")
                        self.reason = (
                            "attachment_inventory_changed_after_download; use a new output directory"
                        )
                        return
                    self.store.db.execute("UPDATE features SET verified=1 WHERE oid=?", (oid,))
                else:
                    if self.bulk:
                        self.bulk.reserve(len(body.encode()))
                    self.store.db.execute(
                        "UPDATE features SET body=?,body_hash=? WHERE oid=?", (body, digest(body), oid)
                    )
        with self.store.db:
            self.store.set("phase", "complete" if verify else "download")

    def item(self, oid, info):
        return FileItem(
            url=f"{self.layer}/{oid}/attachments/{info['id']}",
            name=info.get("name", ""),
            content_type=info.get("contentType", ""),
            expected_size=info["size"],
            native_read=issue_attachment(
                self.issuer,
                self.native_source,
                oid,
                info,
                self.request.token_transport,
                graph=self.graph.scope if self.graph else None,
            )
            if self.issuer
            else None,
            provenance={
                "layer": self.layer,
                "object_id": oid,
                "attachment_id": info["id"],
                "source_sha256": self.snapshot["sha256"],
                "source_id_hash": self.spec["initial_id_hash"],
                "attachment_info": info,
                **(
                    {"bulk_inventory": source}
                    if self.bulk and (source := self.bulk.provenance(oid, info["id"]))
                    else {}
                ),
            },
        )

    def manifest_rows(self):
        for oid, body in self.store.db.execute("SELECT oid,body FROM features ORDER BY oid"):
            if body is None:
                raise ValueError("Attachment manifest cannot use an incomplete inventory")
            for info in decode(body):
                item = self.item(oid, info)
                if self.graph:
                    for association in self.graph.associations(oid):
                        yield item.model_copy(
                            update={"provenance": {**item.provenance, **association}}
                        ).model_dump()
                else:
                    yield item.model_dump()

    def bounded_manifest_rows(self):
        """Bound association expansion before the derived manifest reaches disk."""
        size, count, started = 0, 0, time.monotonic()
        req = self.request
        for row in self.manifest_rows():
            raw_size = len((canonical(row) + "\n").encode())
            size += raw_size
            count += 1
            if raw_size > req.max_line_bytes:
                raise AttachmentStop("attachment_manifest_line_limit")
            if count > req.max_items or size > req.max_manifest_bytes:
                raise AttachmentStop("attachment_manifest_size_or_item_limit")
            if time.monotonic() - started > req.max_validation_seconds or self.remaining() <= 0:
                raise AttachmentStop("attachment_manifest_time_limit")
            yield row

    async def collect_files(self):
        await self.close_transport()  # Release the profile before the child queue leases it.
        if (
            self.remaining() < 0.1
            or self.requests >= self.request.max_requests
            or self.received >= self.request.max_total_bytes
        ):
            raise AttachmentStop("request_byte_or_time_budget_exhausted")
        path = self.directory / "manifest.jsonl"
        try:
            if self.native_source:
                self.issuer = ProfileLease(self.request.access_profile, self.request.profiles_dir)
            manifest = export_jsonl(path, self.bounded_manifest_rows())
        finally:
            if self.issuer:
                self.issuer.close()
                self.issuer = None
        previous = self.store.get("manifest")
        if previous is not None and previous != manifest:
            raise ValueError("Attachment manifest changed; choose a new directory")
        with self.store.db:
            self.store.set("manifest", manifest)
        values = {key: getattr(self.request, key) for key in FileBatchOptions.model_fields}
        values.update(
            max_requests=self.request.max_requests - self.requests,
            max_total_bytes=self.request.max_total_bytes - self.received,
            max_seconds=self.remaining(),
            retry_failed=self.request.retry_failed or bool(self.store.get("retry_verified_files", False)),
        )
        batch = await download_batch(
            path,
            self.directory / "downloads",
            FileBatchOptions(**values),
            client=self.client,
            initial_access=self.store.get("access", {}),
        )
        self.requests += batch.get("requests_this_run", 0)
        self.received += batch.get("body_bytes_received_this_run", 0)
        self.files_attempted += batch.get("files_attempted_this_run", 0)
        self.files_verified = batch.get("accepted", False)
        with self.store.db:
            self.store.set("batch", batch)
            if batch.get("access"):
                self.store.set("access", batch["access"]["origin_states"])
            self.store.set("profile_revision", profile_state(self.request)[1])
            if batch.get("accepted") and self.store.get("phase") == "download":
                self.store.set("phase", "verify")
                self.store.set("retry_verified_files", False)
            elif not batch.get("accepted"):
                self.reason = "file_queue_incomplete"

    async def collect(self):
        self.started = time.monotonic()
        phase = self.store.get("phase")
        try:
            if phase == "inventory":
                await self.inventory()
            if self.store.get("phase") in ("download", "verify", "complete"):
                await self.collect_files()  # Also checks every file on a completed local reuse.
            if self.store.get("phase") == "verify":
                await self.inventory(verify=True)
        except (AttachmentStop, BulkInventoryStop) as exc:
            self.reason = str(exc)
        except TimeoutError:
            self.reason = "run_time_budget_exhausted"
        finally:
            await self.close_transport()
        phase = self.store.get("phase")
        artifacts = {}
        if self.bulk:
            try:
                artifacts = self.bulk.export()
            except BulkInventoryStop as exc:
                self.reason = str(exc)
                self.files_verified = False
        features, inventoried, verified = self.store.db.execute(
            "SELECT count(*),count(body),coalesce(sum(verified),0) FROM features"
        ).fetchone()
        batch = self.store.get("batch", {})
        if phase == "complete" and (features != inventoried or features != verified):
            raise ValueError("Attachment completion disagrees with verified feature inventory")
        complete = phase == "complete" and self.files_verified and batch.get("accepted", False)
        report = {
            "schema_version": 1,
            "status": "complete" if complete else phase if phase == "source_changed" else "partial",
            "phase": phase,
            "accepted": complete,
            "reason": self.reason,
            "coverage": "attachments_of_selected_related_graph_nodes"
            if self.graph
            else "attachments_of_selected_collected_feature_ids",
            "layer": self.layer,
            "features": features,
            "inventoried_features": inventoried,
            "verified_features": verified,
            "files": batch.get("files", 0),
            "manifest": self.store.get("manifest"),
            "source": self.snapshot,
            "batch": batch,
            "requests_this_run": self.requests,
            "response_bytes_this_run": self.received,
            "feature_lists_this_run": self.feature_calls,
            "files_attempted_this_run": self.files_attempted,
            "snapshot_consistency": "attachment_metadata_rechecked_after_download; byte_immutability_not_proven_without_source_checksums",
            "access": {"origin_states": self.store.get("access", {})},
            **(
                {
                    "native_access": {
                        "source_binding": self.native_source.source_binding,
                        "phase_requests": self.native_phases,
                    }
                }
                if self.native_source
                else {}
            ),
            "updated_at": utcnow(),
            **(
                {
                    "inventory_strategy": self.request.inventory_strategy,
                    "inventory_mode": self.bulk.layer["mode"] if self.bulk.layer else "unselected",
                    "inventory_body_bytes": self.bulk.bytes,
                    "bulk_pages": self.bulk.pages,
                    "artifacts": artifacts,
                }
                if self.bulk
                else {}
            ),
        }
        no_symlink(self.directory / "report.json")
        atomic_write(self.directory / "report.json", json.dumps(clean(report), indent=2))
        return clean(report)

    async def run(self):
        no_symlink(self.directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        no_symlink(self.directory / "attachments.lock")
        with ExitStack() as stack:
            try:
                stack.enter_context(FileLock(self.directory / "attachments.lock", timeout=0))
                self.prepare_source(stack)
            except LockTimeout:
                return {
                    "status": "busy",
                    "accepted": False,
                    "reason": "Source collection or attachment job is in use",
                }
            if not (self.directory / "attachments.sqlite3").exists() and any(
                p.name != "attachments.lock" for p in self.directory.iterdir()
            ):
                raise ValueError("Choose an empty attachment output directory")
            self.store = FileStore(self.directory, "attachments")
            stack.callback(self.store.close)
            self.initialize()
            try:
                return await self.collect()
            except (ValueError, OSError) as exc:
                child = getattr(exc, "session_metrics", {})
                exc.session_metrics = {
                    "requests": self.requests + child.get("requests", 0),
                    "response_bytes": self.received + child.get("response_bytes", 0),
                }
                raise


async def harvest_attachments(request, output, *, client=None, initial_access=None):
    if request.session_repair is not None:
        from .arcgis_associated_repair import harvest_with_repair

        return await harvest_with_repair(
            AttachmentJob, request, output, client=client, initial_access=initial_access
        )
    return await AttachmentJob(request, output, client=client, initial_access=initial_access).run()
