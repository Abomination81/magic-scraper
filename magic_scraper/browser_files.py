"""Capture browser-owned downloads before closing their source context."""

import asyncio
import hashlib
import os
import time
import uuid
from urllib.parse import urlsplit

from .artifacts import atomic_write
from .batch import no_symlink
from .batch_spec import digest
from .browser_file_spec import BrowserFile, manifest, payload_path, validate_capture, verify_payload
from .downloads import CHUNK
from .recipes import canonical
from .urls import safe_url
from .browser_inspection import BrowserContentFailure, inspect_file, response_summary, verify_inspection


class BrowserFiles:
    def __init__(self, branch):
        self.branch, self.e = branch, branch.e
        self.tasks, self.ready, self.errors = set(), [], []
        self.events = 0
        self.overflow = False
        self.pages = set()
        self.blocked = {}
        self.attach(branch.page)
        branch.context.on("page", self.attach)

    def attach(self, page):
        if page in self.pages:
            return
        self.pages.add(page)
        page.on("download", self.created)

    def created(self, download):
        self.events += 1
        self.e.browser_file_events += 1
        if self.overflow:
            return
        if (
            self.events > self.e.request.max_browser_files
            or len(self.tasks) >= self.e.request.max_browser_active_downloads
        ):
            self.overflow = True
            self.e.limit_reason = (
                "browser_file_count_budget"
                if self.events > self.e.request.max_browser_files
                else "browser_file_active_budget"
            )
            task = asyncio.create_task(self.branch.context.close())
        else:
            page = download.page
            target = self.branch.targets.pages.get(page) or self.branch.targets.created(page)
            active = dict(target.active or self.branch.active)
            try:
                event = (
                    self.branch.native.download_started(download, target, active)
                    if self.branch.native
                    else None
                )
            except Exception as exc:
                self.errors.append(exc)
                self.overflow = True
                task = asyncio.create_task(self.branch.context.close())
            else:
                task = asyncio.create_task(self.capture(download, target, active, event))
        self.tasks.add(task)
        task.add_done_callback(self.finished)

    def finished(self, task):
        if task not in self.tasks:
            return
        self.tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            self.errors.append(task.exception())

    async def capture(self, download, target, active, event=None):
        from .explore import LimitReached

        stage = self.e.output / "browser-staging"
        no_symlink(stage)
        stage.mkdir(mode=0o700, exist_ok=True)
        tmp = stage / (uuid.uuid4().hex + ".part")
        source = download.page.url
        scheme = urlsplit(download.url).scheme
        try:
            if scheme not in {"http", "https", "blob", "data"}:
                raise ValueError("browser_file_scheme_unsupported")
            if scheme in {"http", "https"} and not self.e.discovery.transport.in_scope(download.url):
                raise ValueError("browser_file_out_of_scope")
            if source in {"about:blank", "about:srcdoc"} and not download.page.is_closed():
                source = await download.page.evaluate("document.baseURI")
            async with asyncio.timeout(self.e.request.max_browser_download_seconds):
                # Playwright cancels the outstanding protocol future when its
                # calling task ends cancelled. The parent converts that to a timeout.
                await asyncio.create_task(download.save_as(tmp))
            no_symlink(tmp)
            tmp.chmod(0o600)
            size = tmp.stat().st_size
            # These count captured representations, not wire bytes or browser temporary disk.
            self.e.discovery.transport.bytes += size
            self.e.browser_file_bytes += size
            if size > self.e.request.max_browser_file_bytes:
                raise LimitReached("browser_file_byte_budget")
            if self.e.discovery.transport.bytes > self.e.request.max_total_bytes:
                raise LimitReached("captured_byte_budget")
            hashed = hashlib.sha256()
            started = time.monotonic()
            with tmp.open("rb") as stream:
                while chunk := stream.read(CHUNK):
                    hashed.update(chunk)
                    if time.monotonic() - started > self.e.request.max_validation_seconds:
                        raise LimitReached("browser_file_validation_budget")
                os.fsync(stream.fileno())
            key = hashed.hexdigest()
            dest = payload_path(self.e.output, key)
            dest.parent.mkdir(mode=0o700, exist_ok=True)
            if dest.exists():
                verify_payload(dest, {"sha256": key, "bytes": size})
            else:
                os.replace(tmp, dest)
                fd = os.open(dest.parent, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            name = download.suggested_filename
            if len(name) > 1000:
                raise ValueError("browser_file_name_limit")
            self.ready.append(
                dict(
                    target=target,
                    active=active,
                    sha256=key,
                    bytes=size,
                    name=name,
                    source_url=source,
                    download_url=download.url,
                    scheme=scheme,
                    native_event=event,
                )
            )
            if event is not None:
                self.branch.native.download_finished(event, sha256=key, size=size)
        except TimeoutError as exc:
            if event is not None:
                self.branch.native.download_finished(event, error=exc)
            raise LimitReached("browser_file_time_budget") from exc
        except Exception as exc:
            if event is not None:
                self.branch.native.download_finished(event, error=exc)
            raise
        finally:
            tmp.unlink(missing_ok=True)
            try:
                await asyncio.wait_for(download.cancel(), 1)
            except Exception:
                pass

    async def wait(self):
        from .explore import LimitReached

        while self.tasks:
            pending = list(self.tasks)
            await asyncio.gather(*pending, return_exceptions=True)
            for task in pending:
                self.finished(task)
        metadata_error = None
        if self.branch.native:
            try:
                # Download events can schedule observations after Branch's first
                # drain. Seal only after their response metadata is terminal.
                await self.branch.native.normal.wait()
            except Exception as exc:
                metadata_error = exc
        if not self.ready:
            if self.errors:
                raise self.errors[0]
            return
        targets = await self.branch.targets.descriptors()
        profile = self.e.discovery.transport.profile
        generation = digest(canonical(self.e.contract()))
        if self.branch.native:
            self.branch.native.correlate()
        started = time.monotonic()

        def tick():
            if time.monotonic() - started > self.e.request.max_validation_seconds:
                raise LimitReached("browser_file_validation_budget")

        for value in self.ready:
            target, active = value["target"], value["active"]
            inspection = inspect_file(
                payload_path(self.e.output, value["sha256"]),
                value,
                response_summary(value.get("native_event"), self.e.native_responses, scheme=value["scheme"]),
                tick,
            )
            item = BrowserFile(
                schema_version=inspection["version"] + 1,
                inspection=inspection,
                id="0" * 64,
                sha256=value["sha256"],
                bytes=value["bytes"],
                name=value["name"],
                source_url=safe_url(value["source_url"]),
                source_url_hash=digest(value["source_url"]),
                scheme=value["scheme"],
                download_url=safe_url(value["download_url"])
                if value["scheme"] in {"http", "https"}
                else value["scheme"] + ":",
                action_id=active.get("action_id", ""),
                phase=active.get("phase", "navigation"),
                target_id=target.id,
                targets=targets,
                profile_identity=profile.data["id"] if profile else None,
                generation=generation,
            )
            item.id = item.identity()
            if item.id not in self.e.browser_files:
                if len(self.e.browser_files) >= self.e.request.max_browser_files:
                    raise LimitReached("browser_file_count_budget")
                raw = item.model_dump()
                validate_capture(raw, self.e.replay_actions)
                self.e.browser_files[item.id] = raw
                proof = self.e.discovery.graph.proof(
                    item.source_url, "browser_download", content_hash=item.sha256
                )
                node = self.e.discovery.graph.node(
                    "browser_file",
                    item.source_url,
                    key=item.id,
                    state="observed",
                    evidence=proof,
                    capture_id=item.id,
                    sha256=item.sha256,
                    bytes=item.bytes,
                    target_id=item.target_id,
                )
                if item.action_id in self.e.action_nodes:
                    self.e.discovery.graph.link(
                        self.e.action_nodes[item.action_id], node, "produces_file", proof
                    )
            if value.get("native_event") is not None:
                value["native_event"].update(outcome="saved", capture_id=item.id)
            if not inspection["eligible"]:
                self.blocked[item.id] = inspection["classification"]
                self.observe_failure(value, inspection["classification"], item.id)
        self.ready.clear()
        if metadata_error:
            raise metadata_error
        if self.errors:
            raise self.errors[0]

    def observe_failure(self, value, classification, source_id):
        transport = self.e.discovery.transport
        operations = set()
        records = []
        # Use the same actual request context as admission. A response may have
        # several candidates; quarantine each observed operation conservatively,
        # without claiming a unique response/download association.
        for request, record in self.branch.exchanges.items():
            if (
                request.url != value["download_url"]
                or record.get("action_id", "") != value["active"].get("action_id", "")
                or record.get("blocked")
            ):
                continue
            try:
                owner = request.frame.page
            except ValueError:
                continue
            if owner is value["target"].page:
                operations.add(transport.operation_key(request.url, request.method, request.post_data))
                records.append(record)
        if getattr(self.e, "renewal", None):
            self.e.renewal.observe("file", source_id, classification, records)
        if classification in {"challenge", "authentication_required", "forbidden"} and value["scheme"] in {
            "http",
            "https",
        }:
            for operation in sorted(operations or {""}):
                transport.access.observe(value["download_url"], classification, operation=operation)

    def failure(self):
        if self.blocked:
            return BrowserContentFailure(self.blocked, next(iter(self.blocked.values())))
        return None

    async def close(self):
        for task in list(self.tasks):
            task.cancel()
        if self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)


def validate_files(e):
    if e.browser_files and not e.request.capture_browser_files:
        raise ValueError("Browser file capture policy changed")
    if len(e.browser_files) > e.request.max_browser_files:
        raise ValueError("Browser file inventory exceeds requested bounds")
    started = time.monotonic()
    checked = set()

    def tick():
        if time.monotonic() - started > e.request.max_validation_seconds:
            raise ValueError("Browser file validation time bound exceeded")

    for key, raw in e.browser_files.items():
        item = validate_capture(raw, e.replay_actions)
        if key != item.id or item.generation != digest(canonical(e.contract())):
            raise ValueError("Browser file generation identity changed")
        if item.bytes > e.request.max_browser_file_bytes:
            raise ValueError("Saved browser file exceeds requested bounds")
        if item.sha256 not in checked:
            verify_payload(payload_path(e.output, item.sha256), raw, tick)
            checked.add(item.sha256)
        verify_inspection(payload_path(e.output, item.sha256), raw, tick)


def export_files(e):
    path = e.output / "browser-files.json"
    no_symlink(path)
    atomic_write(path, canonical(manifest(list(e.browser_files.values()))))
    return {
        "path": str(path),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "bytes": path.stat().st_size,
        "rows": len(e.browser_files),
    }


def prune_files(e):
    """Under the UI lock, discard only task-owned uncommitted transfer artifacts."""
    owned = {row["sha256"] for row in e.browser_files.values()}
    for folder in ("browser-staging", "browser-blobs"):
        directory = e.output / folder
        no_symlink(directory)
        if not directory.exists():
            continue
        for path in directory.iterdir():
            no_symlink(path)
            name = path.stem if folder == "browser-staging" else path.name
            length = 32 if folder == "browser-staging" else 64
            if (
                not path.is_file()
                or len(name) != length
                or any(c not in "0123456789abcdef" for c in name)
                or folder == "browser-staging"
                and path.suffix != ".part"
            ):
                raise ValueError("Unrecognized browser capture staging artifact")
            if folder == "browser-staging" or name not in owned:
                path.unlink()
