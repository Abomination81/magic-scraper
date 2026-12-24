"""Durable, automatic handoffs between resource discovery and acquisition engines."""

import json
import time
from itertools import islice
from pathlib import Path
from urllib.parse import urlsplit

from filelock import FileLock, Timeout as LockTimeout

from .access import AccessController
from .acquiring.execution import run_job
from .acquiring.handoffs import extraction_format, plan_discovery_task, plan_handoffs
from .acquiring.records import delivery_items
from .acquisition_captures import initialize_captures
from .acquisition_identity import contract as acquisition_contract, discovery_revision
from .acquisition_spec import AcquisitionRequest
from .acquisition_store import AcquisitionLimit, AcquisitionStore, Snapshots
from .acquisition_tableau import repair_for
from .artifacts import atomic_write
from .batch import no_symlink
from .batch_spec import digest
from .dataset_source import decode
from .delimited_spec import named_delimited
from .file_batch import export_jsonl, profile_state, repaired_states
from .frontier_store import FrontierStore
from .recipes import CollectionRecipe, canonical
from .urls import clean


class Acquisition:
    def __init__(self, request, output, *, client=None):
        self.request, self.directory, self.client = request, Path(output).expanduser().absolute(), client
        self.store = self.snapshots = None
        self.started = time.monotonic()
        self.stages = self.requests = self.received = 0
        self.reason = ""
        self.attempted = set()
        self.access = AccessController()

    def job_directory(self, job):
        path = self.directory / ("discovery" if job["kind"] == "discovery" else "jobs/" + job["id"])
        self.snapshots.check_path(path)
        return path

    def issue(self, key, reason, source):
        self.store.put("issue", key, {"id": key, "reason": reason, "source": source})

    def enqueue(self, kind, spec, source, parent=""):
        if kind == "api" and not spec.get("access_binding"):
            spec = {k: v for k, v in spec.items() if k != "access_binding"}
        key = "discovery" if kind == "discovery" else digest(canonical([kind, spec]))
        if self.store.read("job", key) is None:
            if self.store.count("job") >= self.request.max_jobs:
                raise AcquisitionLimit("job_limit")
            self.store.put(
                "job",
                key,
                {
                    "id": key,
                    "kind": kind,
                    "spec": spec,
                    "parent": parent,
                    "status": "pending",
                    "attempts": 0,
                    "result": None,
                    "artifacts": {},
                },
            )
        association = {"job": key, "source": source}
        self.store.put("association", digest(canonical(association)), association)
        return key

    def initialize(self):
        # Inspect identity only; actual child transports still reject expired credentials.
        # A pending child with declared renewal must be able to reach its repair workflow.
        identity, revision, access, policy = profile_state(
            self.request.discovery, with_policy=True, allow_expired=True
        )
        old = self.store.get("contract")
        contract = acquisition_contract(self.request, identity, old)
        if old:
            self.store.validate()
            for receipt in self.store.rows("artifact"):
                self.snapshots.verify(receipt)
        elif self.store.count("job"):
            raise ValueError("Acquisition checkpoint has no contract")
        self.snapshots.prune_uncommitted()
        runtime = self.store.read("runtime", "state", {})
        states = runtime.get("access", {})
        if runtime.get("profile_revision") != revision:
            states = {**states, **access}
        self.access.states = (
            repaired_states(states) if self.request.retry_failed and policy != "scoped" else states
        )
        if self.request.retry_failed:
            from .native_retry import clear_manual_holds

            self.access.states = clear_manual_holds(self.access.states)
        self.profile_revision = revision
        with self.store.transaction():
            self.store.set("contract", contract)
            self.enqueue("discovery", {}, {"kind": "seed"})
            for recipe in self.request.exports:
                if urlsplit(recipe.url).netloc not in {
                    urlsplit(self.request.discovery.url).netloc,
                    *self.request.discovery.allowed_hosts,
                    *(urlsplit(u).netloc for u in self.request.discovery.seed_urls),
                }:
                    raise ValueError("Explicit export endpoint is outside discovery scope")
                self.enqueue("export", recipe.model_dump(), {"kind": "explicit_export"})
            initialize_captures(self)
            # A request may add resources or raise depth/limits without resetting child jobs.
            revision_key, revision_changed = discovery_revision(
                self.request.discovery, self.store.get("discovery_request")
            )
            if revision_changed:
                job = self.store.read("job", "discovery")
                job["status"] = "pending"
                self.store.put("job", "discovery", job)
            self.store.set("discovery_request", revision_key)
            for spec in self.request.discovery.imports:
                source = spec.model_dump()
                source["path"] = str(Path(spec.path).expanduser().absolute())
                key = digest(canonical(source))
                if self.store.read("input", key) is None:
                    receipt = self.snapshots.capture(source["path"])
                    self.store.put("input", key, {"id": key, "source": source, "snapshot": receipt})
                    self.add_handoff({**source, "path": receipt["path"]}, {"input": key})
            self.save_runtime()

    def save_runtime(self):
        self.store.put(
            "runtime", "state", {"access": self.access.states, "profile_revision": self.profile_revision}
        )

    def add_handoff(self, spec, source):
        key = digest(canonical([spec, source]))
        if self.store.read("handoff", key) is None:
            self.store.put("handoff", key, {"id": key, "spec": spec, "source": source, "status": "pending"})

    def options(self, options):
        r, d = self.request, self.request.discovery
        values = options.model_dump()
        for name in ("access_profile", "profiles_dir", "allowed_hosts", "allow_private", "respect_robots"):
            if name in values:
                values[name] = getattr(d, name)
        if "allowed_hosts" in values:
            # A child endpoint is not an implicit new scope grant.
            values["allowed_hosts"] = sorted(
                set([urlsplit(d.url).netloc, *d.allowed_hosts, *(urlsplit(u).netloc for u in d.seed_urls)])
            )
        for key, remaining in (
            ("max_requests", r.max_requests - self.requests),
            ("max_total_bytes", r.max_total_bytes - self.received),
            ("max_seconds", r.max_seconds - (time.monotonic() - self.started)),
        ):
            if key in values:
                values[key] = min(values[key], remaining)
        if "retry_failed" in values:
            values["retry_failed"] = r.retry_failed
        return values

    def jsonl(self, path):
        with Path(path).open("rb") as stream:
            index = 0
            while raw := stream.readline(self.request.max_line_bytes + 1):
                if len(raw) > self.request.max_line_bytes:
                    raise AcquisitionLimit("artifact_line_byte_limit")
                index += 1
                yield index, decode(raw)

    def record_handoffs(self, job, artifacts):
        kind = job["kind"]
        name = "links" if kind == "pdf" else "dataset"
        if name not in artifacts or (kind != "pdf" and not self.request.follow_record_links):
            return
        receipt = artifacts[name]
        tmp = self.directory / "links.tmp.jsonl"
        no_symlink(tmp)

        try:
            exported = export_jsonl(tmp, delivery_items(self, job, receipt))
            if exported["rows"]:
                handoff = self.snapshots.capture(tmp, exported)
                self.add_handoff(
                    {"path": handoff["path"], "kind": "resources", "base_url": ""}, {"job": job["id"]}
                )
        finally:
            tmp.unlink(missing_ok=True)

    def discovery_handoffs(self):
        directory = self.directory / "discovery"
        # The child lock excludes a concurrent direct frontier writer during inspection.
        with FileLock(directory / "frontier.lock", timeout=0):
            child = FrontierStore(directory, self.request.discovery)
            try:
                child.validate()
                for task in child.rows("task"):
                    plan_discovery_task(self, task)
            finally:
                child.close()

    def file_handoffs(self, job, artifacts):
        for _, row in self.jsonl(artifacts["files"]["path"]):
            if row["status"] != "complete":
                continue
            payload = self.snapshots.pin(row["file"])
            result = row["result"]
            if payload["sha256"] != result["sha256"] or payload["bytes"] != result["bytes"]:
                raise ValueError("Downloaded payload disagrees with the child receipt")
            kind, enabled = extraction_format(self.request, row, payload, repository=False)
            if enabled:
                spec = {"source": job["id"], "sha256": payload["sha256"]}
                if kind == "delimited" and not named_delimited(
                    row["item"]["name"], row["item"].get("content_type", "")
                ):
                    spec["delimited_url_names"] = True
                self.enqueue(kind, spec, {"file_job": job["id"], "payload": payload}, job["id"])
            else:
                self.issue(
                    job["id"],
                    "file_preserved_without_automatic_extraction",
                    {"file_job": job["id"], "format": kind or "other"},
                )

    def capture_result(self, job, result):
        artifacts = {}
        if job["kind"] == "browser":
            for name, filename in (("browser_report", "report.json"), ("captures", "api-captures.jsonl")):
                path = self.job_directory(job) / filename
                if path.exists():
                    artifacts[name] = self.snapshots.capture(path)
        receipts = dict(result.get("artifacts", {}))
        if job["kind"] in {"hub", "attachments"}:
            batch = result.get("batch") or {}
            for name, receipt in batch.get("artifacts", {}).items():
                receipts["file_associations" if name == "associations" else name] = receipt
            if result.get("content_verification"):
                receipts["content_verification"] = result["content_verification"]
        for name, receipt in receipts.items():
            if isinstance(receipt, dict) and "sha256" in receipt and "bytes" in receipt:
                self.snapshots.check_path(receipt["path"])
                artifacts[name] = self.snapshots.capture(receipt["path"], receipt)
            elif name == "binary_pack" and isinstance(receipt, str):
                # Binary packs can grow during extraction. Only pin them when the child accepts completion.
                if result.get("accepted"):
                    artifacts[name] = self.snapshots.pin(receipt)
        report = self.directory / "report.tmp.json"
        no_symlink(report)
        try:
            atomic_write(report, canonical(result))
            artifacts["report"] = self.snapshots.capture(report)
        finally:
            report.unlink(missing_ok=True)
        return artifacts

    def hub_handoffs(self, job, artifacts):
        for _, row in self.jsonl(artifacts["files"]["path"]):
            if row["status"] != "complete":
                raise ValueError("Accepted Hub result contains an unfinished file")
            payload = self.snapshots.pin(row["file"])
            if (payload["sha256"], payload["bytes"]) != (row["result"]["sha256"], row["result"]["bytes"]):
                raise ValueError("Repository payload disagrees with its download receipt")
            reference = {
                "job": job["id"],
                "file": row["task"],
                "url": row["item"]["url"],
                "source": row["item"]["provenance"],
                "payload": payload,
            }
            if job["spec"].get("source_kind") == "relations":
                reference["association_artifact"] = artifacts["file_associations"]
            if "attachment_inventory" in artifacts:
                reference["inventory_artifact"] = artifacts["attachment_inventory"]
            key = digest(canonical([job["id"], row["task"]]))
            self.store.put("native_file", key, reference)
            kind, enabled = extraction_format(self.request, row, payload, repository=True)
            if enabled:
                # One extractor per format/queue; each file contributes its own lineage association.
                self.enqueue(
                    kind, {"source": job["id"], "queue": "downloads", "format": kind}, reference, job["id"]
                )
            else:
                self.issue(key, "file_preserved_without_automatic_extraction", reference)

    def api_repair(self, recipe, requests_dir=None):
        from .session_repair import matches_probe
        from .tableau_spec import is_view

        if self.request.tableau is not None and (
            recipe.adapter == "tableau" or recipe.adapter == "auto" and is_view(recipe.url)
        ):
            return repair_for(self, recipe)
        repair = self.request.harvest.session_repair
        return repair if repair and matches_probe(recipe, repair, requests_dir) else None

    async def execute(self, job):
        kind, directory = job["kind"], self.job_directory(job)
        pending = []
        if kind == "discovery":
            pending = list(islice(self.store.rows("handoff", "pending"), 100))
        result = await run_job(self, job, directory, pending)

        metrics = result.get("metrics", {})
        self.requests += metrics.get("requests", result.get("requests_this_run", 0))
        self.received += metrics.get(
            "response_bytes",
            result.get("body_bytes_received_this_run", result.get("response_bytes_this_run", 0)),
        )
        self.access.states = {
            **self.access.states,
            **metrics.get("access", result.get("access", {})).get("origin_states", {}),
        }
        with self.store.transaction():
            artifacts = self.capture_result(job, result)
            plan_handoffs(self, kind, job, result, artifacts)
            for handoff in pending:
                handoff["status"] = "delivered"
                self.store.put("handoff", handoff["id"], handoff)
            complete = result.get(
                "accepted", result.get("frontier_exhausted", result.get("status") == "complete")
            )
            if kind == "browser":
                complete = result.get("ui_frontier_status") == "exhausted" and not result.get(
                    "coverage", {}
                ).get("capture_incomplete")
            job.update(status="complete" if complete else "partial", result=result, artifacts=artifacts)
            self.store.put("job", job["id"], job)
            self.save_runtime()

    def next_job(self):
        if self.store.db.execute(
            "SELECT 1 FROM entries WHERE kind='handoff' AND status='pending' LIMIT 1"
        ).fetchone():
            job = self.store.read("job", "discovery")
            if job["status"] != "failed" or self.request.retry_failed:
                return job
        for job in self.store.rows("job"):
            if job["id"] in self.attempted or job["status"] == "complete":
                continue
            if job["status"] == "failed" and not self.request.retry_failed:
                continue
            if (
                job["parent"]
                and self.store.read("job", job["parent"])["status"] != "complete"
                and not (
                    job["spec"].get("browser_file_source")
                    and job["spec"].get("browser_file_validation_version") == 1
                )
                and job["kind"]
                in {
                    "pdf",
                    "parquet",
                    "delimited",
                    "spreadsheet",
                    "archive",
                    "jsonlines",
                    "jsondocuments",
                    "attachments",
                    "related",
                }
            ):
                continue
            return job
        return None

    def report(self):
        artifacts = {}
        for kind, name in (
            ("job", "jobs"),
            ("association", "associations"),
            ("handoff", "handoffs"),
            ("issue", "issues"),
            ("input", "inputs"),
        ):
            artifacts[name] = export_jsonl(
                self.directory / (name + ".jsonl"), (clean(row) for row in self.store.rows(kind))
            )
        counts = dict(
            self.store.db.execute("SELECT status,count(*) FROM entries WHERE kind='job' GROUP BY status")
        )
        if (
            self.request.hub is not None
            or self.request.arcgis is not None
            or self.request.archive is not None
            or any(b.capture_browser_files for b in self.request.browser_jobs)
        ):
            artifacts["native_files"] = export_jsonl(
                self.directory / "native-files.jsonl", (clean(row) for row in self.store.rows("native_file"))
            )
        if self.request.jsonlines is not None or self.request.jsondocuments is not None:
            artifacts["file_links"] = export_jsonl(
                self.directory / "file-links.jsonl", (clean(row) for row in self.store.rows("file_link"))
            )
        pending = self.store.db.execute(
            "SELECT count(*) FROM entries WHERE kind='handoff' AND status='pending'"
        ).fetchone()[0]
        jobs = sum(counts.values())
        exhausted = counts.get("complete", 0) == jobs and not pending and not self.reason
        report = {
            "schema_version": 1,
            "status": "complete" if exhausted else "partial",
            "pipeline_exhausted": exhausted,
            "whole_site_complete": False,
            "coverage": "observed_resources_and_supported_acquisition_handoffs",
            "reason": self.reason,
            "jobs": jobs,
            "states": counts,
            "stages_this_run": self.stages,
            "requests_this_run": self.requests,
            "body_bytes_received_this_run": self.received,
            "pending_handoffs": pending,
            "delivered_links": self.store.count("delivery"),
            "issues": self.store.count("issue"),
            "checkpoint_payload_bytes": self.store.inventory["bytes"],
            "pinned_artifact_bytes": self.store.get("snapshot_bytes", 0),
            "artifacts": artifacts,
            "discovery_report": str(self.directory / "discovery/frontier-report.json"),
            "limitations": [
                "Completion is limited to supported jobs discovered under the selected scope and bounds.",
                "Completed reuse verifies local snapshots and pinned payloads, not current remote freshness.",
                "Collection covers observed GET records, declared read captures, configured browser jobs and recognized exports; unobserved operations remain outside coverage.",
                "Time limits are cooperative between stages; synchronous extraction/validation uses its own bounds.",
                "Byte accounting covers engine-observed response bodies, not all wire traffic; an engine chunk can cross a stop threshold.",
            ],
        }
        atomic_write(self.directory / "acquisition-report.json", json.dumps(clean(report), indent=2))
        return clean(report)

    async def run(self):
        self.directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        no_symlink(self.directory)
        no_symlink(self.directory / "acquisition.lock")
        lock = FileLock(self.directory / "acquisition.lock")
        try:
            lock.acquire(timeout=0)
        except LockTimeout:
            raise ValueError("Acquisition workflow is already locked") from None
        try:
            if not (self.directory / "acquisition.sqlite3").exists() and any(
                p.name != "acquisition.lock" for p in self.directory.iterdir()
            ):
                raise ValueError("New acquisition workflow requires an empty output directory")
            self.store = AcquisitionStore(self.directory, self.request)
            self.snapshots = Snapshots(self.directory, self.store, self.request)
            self.initialize()
            while self.stages < self.request.max_stages_per_run:
                if (
                    self.requests >= self.request.max_requests
                    or self.request.max_total_bytes - self.received < 1024
                ):
                    self.reason = "request_or_byte_budget"
                    break
                if self.request.max_seconds - (time.monotonic() - self.started) < 0.1:
                    self.reason = "run_time_budget"
                    break
                job = self.next_job()
                if job is None:
                    break
                self.stages += 1
                self.attempted.add(job["id"])
                job["attempts"] += 1
                with self.store.transaction():
                    self.store.put("job", job["id"], job)
                try:
                    gate = (
                        self.access.gate(job["spec"].get("url", ""), job["spec"].get("access_binding", ""))
                        if job["kind"] in {"api", "file", "export"}
                        else ""
                    )
                    if gate in {"authentication_required", "forbidden", "challenge"} and job["kind"] == "api":
                        if self.api_repair(
                            CollectionRecipe.model_validate(job["spec"]),
                            self.directory / "requests"
                            if job["spec"].get("request_ref")
                            else self.request.harvest.requests_dir,
                        ):
                            gate = ""
                    if gate:
                        with self.store.transaction():
                            job.update(
                                status="partial",
                                result={"status": "partial", "reason": "shared_access:" + gate},
                            )
                            self.store.put("job", job["id"], job)
                        continue
                    await self.execute(job)
                except AcquisitionLimit as exc:
                    consumed = getattr(exc, "session_metrics", {})
                    self.requests += consumed.get("requests", 0)
                    self.received += consumed.get("response_bytes", 0)
                    self.reason = str(exc)
                    break
                except (ValueError, OSError, LockTimeout) as exc:
                    consumed = getattr(exc, "session_metrics", {})
                    self.requests += consumed.get("requests", 0)
                    self.received += consumed.get("response_bytes", 0)
                    with self.store.transaction():
                        job.update(
                            status="failed",
                            result={
                                "status": "failed",
                                "reason": type(exc).__name__,
                                "detail": str(exc)[:1000],
                                **({"metrics": consumed} if consumed else {}),
                            },
                        )
                        self.store.put("job", job["id"], job)
                        self.save_runtime()
                    # A failed import must not make the discovery stage spin on the same handoff.
                    if job["kind"] == "discovery":
                        break
            if self.stages >= self.request.max_stages_per_run and self.next_job():
                self.reason = "stage_run_budget"
            return self.report()
        finally:
            if self.store:
                self.store.close()
            lock.release()


async def acquire_site(request: AcquisitionRequest, output_dir, *, client=None):
    return await Acquisition(request, output_dir, client=client).run()
