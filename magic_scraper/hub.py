"""Revision-pinned Hugging Face repository inventories, files, and source-hash checks."""

import asyncio
import fnmatch
import hashlib
import json
import re
import time
from collections import Counter
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from filelock import FileLock, Timeout as LockTimeout
from pydantic import Field, field_validator, model_serializer

from .artifacts import atomic_write
from .batch import no_symlink
from .batch_spec import digest
from .dataset_source import decode, file_mark
from .discovery import Discovery
from .downloads import CHUNK, hash_file
from .collection_replay import EXPIRED, profile_transport
from .file_batch import (
    FileBatchOptions,
    FileItem,
    FileStore,
    download_batch,
    export_jsonl,
    profile_state,
    profile_details,
    repaired_states,
)
from .models import DiscoveryRequest, utcnow
from .hub_access import issue_file_read, revision_url, signing_key
from .native_access import configure_native
from .sessions import PrepareSessionRequest
from .recipes import canonical
from .transport import Transport
from .urls import normalize_url


class HubRequest(FileBatchOptions):
    access_binding: str = Field(default="", pattern=r"^(?:[a-f0-9]{64})?$")
    session_repair: PrepareSessionRequest | None = None
    max_session_repairs: int = Field(default=1, ge=0, le=3)

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        if not self.access_binding:
            value.pop("access_binding", None)
        if self.session_repair is None:
            value.pop("session_repair", None)
            if self.max_session_repairs == 1:
                value.pop("max_session_repairs", None)
        return value

    repo_id: str = Field(min_length=1, max_length=200)
    repo_type: Literal["dataset", "model", "space"] = "dataset"
    revision: str = Field(default="main", min_length=1, max_length=500)
    hub_url: str = "https://huggingface.co"
    include: list[str] = Field(default_factory=lambda: ["*"], min_length=1, max_length=100)
    exclude: list[str] = Field(default_factory=list, max_length=100)
    require_files: bool = True
    page_size: int = Field(default=1000, ge=1, le=1000)
    max_pages_per_run: int = Field(default=20, ge=1, le=100_000)
    max_tree_pages: int = Field(default=100_000, ge=1, le=1_000_000)
    max_entries: int = Field(default=2_000_000, ge=1, le=100_000_000)
    max_inventory_bytes: int = Field(default=1024**3, ge=1, le=100 * 1024**3)
    max_response_bytes: int = Field(default=2_000_000, ge=1024, le=20_000_000)

    @field_validator("repo_id")
    @classmethod
    def valid_repo(cls, value):
        if (
            not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)?", value)
            or ".." in value
            or "--" in value
            or value.endswith((".git", ".", "-"))
        ):
            raise ValueError("Expected a Hub repository ID, not a URL or traversal path")
        return value

    @field_validator("revision")
    @classmethod
    def valid_revision(cls, value):
        if any(ord(c) < 32 for c in value) or value in (".", ".."):
            raise ValueError("Invalid repository revision")
        return value

    @field_validator("hub_url")
    @classmethod
    def valid_hub(cls, value):
        value = normalize_url(value)
        parts = urlsplit(value)
        if parts.path != "/" or parts.query or parts.fragment:
            raise ValueError("hub_url must be an HTTP(S) origin")
        return value.rstrip("/")

    @field_validator("include", "exclude")
    @classmethod
    def valid_patterns(cls, values):
        if any(not v or len(v) > 1000 or any(ord(c) < 32 for c in v) for v in values):
            raise ValueError("Selection patterns must be nonempty and bounded")
        return values


class HubStop(Exception):
    pass


def entry(value):
    if not isinstance(value, dict) or value.get("type") not in ("file", "directory"):
        raise ValueError("Unsupported or missing repository entry type")
    path, oid = value.get("path"), value.get("oid")
    if (
        not isinstance(path, str)
        or not path
        or len(path) > 2000
        or "\\" in path
        or any(ord(c) < 32 for c in path)
        or any(p in ("", ".", "..") for p in path.split("/"))
    ):
        raise ValueError("Invalid repository entry path")
    if not isinstance(oid, str) or not re.fullmatch(r"[a-f0-9]{40}", oid):
        raise ValueError("Unsupported repository Git object hash")
    result = {"type": value["type"], "path": path, "oid": oid}
    if value["type"] == "file":
        size = value.get("size")
        if type(size) is not int or not 0 <= size <= 10 * 1024**4:
            raise ValueError("Invalid repository file size")
        result["size"] = size
        lfs = value.get("lfs")
        if lfs is not None:
            if (
                not isinstance(lfs, dict)
                or lfs.get("size") != size
                or type(lfs.get("size")) is not int
                or not isinstance(lfs.get("oid"), str)
                or not re.fullmatch(r"[a-f0-9]{64}", lfs["oid"])
                or type(lfs.get("pointerSize")) is not int
                or lfs["pointerSize"] < 0
            ):
                raise ValueError("Invalid LFS content checksum/size contract")
            result["lfs"] = {k: lfs[k] for k in ("oid", "size", "pointerSize")}
        if value.get("xetHash") is not None:
            if (
                not lfs
                or not isinstance(value["xetHash"], str)
                or not re.fullmatch(r"[a-f0-9]{64}", value["xetHash"])
            ):
                raise ValueError(
                    "Xet-backed entries need an independently advertised raw-content LFS checksum"
                )
            result["xetHash"] = value["xetHash"]
    return result


class HubJob:
    def __init__(self, request, directory, *, client=None, initial_access=None):
        self.request, self.directory, self.client = request, Path(directory).expanduser().absolute(), client
        self.store = self.transport = None
        self.requests = self.received = self.pages = 0
        self.started = time.monotonic()
        self.reason = ""
        self.issuer = None
        self.native_phases = Counter()
        self.files_verified = self.hashes_verified = False
        self.api = f"{request.hub_url}/api/{request.repo_type}s/{request.repo_id}"
        self.initial_access = initial_access or {}

    def tree_url(self):
        return self.api + "/tree/" + self.store.get("commit")

    def first_page(self):
        return (
            self.tree_url()
            + "?"
            + urlencode({"recursive": "true", "expand": "false", "limit": self.request.page_size})
        )

    def next_link(self, raw):
        if not raw:
            return None
        if len(raw) > 20_000:
            raise ValueError("Pagination Link header exceeds bound")
        pattern = r'<([^<>]+)>\s*;\s*rel=(?:"([^"]+)"|([^;,\s]+))'
        found = list(re.finditer(pattern, raw))
        remainder = re.sub(pattern, "", raw).strip(" ,\t")
        if not found or remainder:
            raise ValueError("Unsupported or malformed pagination Link header")
        targets = [m[1] for m in found if "next" in (m[2] or m[3]).split()]
        if len(targets) > 1:
            raise ValueError("Multiple next-page links")
        if not targets:
            return None
        url = normalize_url(targets[0], self.first_page())
        p, root = urlsplit(url), urlsplit(self.tree_url())
        params = parse_qsl(p.query, keep_blank_values=True)
        query = dict(params)
        if (
            len(url) > 8000
            or (p.scheme, p.netloc, p.path) != (root.scheme, root.netloc, root.path)
            or p.fragment
            or len(query) != len(params)
            or set(query) - {"recursive", "expand", "limit", "cursor"}
            or query.get("recursive") != "true"
            or query.get("expand", "false") != "false"
            or not query.get("cursor")
        ):
            raise ValueError("Pagination escaped the pinned repository tree")
        if "limit" in query and (not query["limit"].isdigit() or not 1 <= int(query["limit"]) <= 1000):
            raise ValueError("Unsupported pagination page size")
        return url

    def validate_tree_read(self, url):
        p, tree = urlsplit(url), urlsplit(self.tree_url())
        pairs = parse_qsl(p.query, keep_blank_values=True)
        query = dict(pairs)
        if (
            len(url) > 8000
            or (p.scheme, p.netloc, p.path) != (tree.scheme, tree.netloc, tree.path)
            or p.fragment
            or len(pairs) != len(query)
            or set(query) - {"recursive", "expand", "limit", "cursor"}
            or query.get("recursive") != "true"
            or query.get("expand", "false") != "false"
            or "cursor" in query
            and not query["cursor"]
            or "limit" in query
            and (not query["limit"].isdigit() or not 1 <= int(query["limit"]) <= 1000)
        ):
            raise ValueError("Tree read escaped the pinned repository contract")

    def selected(self, path):
        return any(fnmatch.fnmatchcase(path, p) for p in self.request.include) and not any(
            fnmatch.fnmatchcase(path, p) for p in self.request.exclude
        )

    def initialize(self):
        db, store = self.store.db, self.store
        db.executescript("""
          CREATE TABLE IF NOT EXISTS pages(phase TEXT NOT NULL,number INTEGER NOT NULL,url TEXT NOT NULL,
            next_url TEXT,count INTEGER NOT NULL,seal TEXT NOT NULL,PRIMARY KEY(phase,number),UNIQUE(phase,url));
          CREATE TABLE IF NOT EXISTS entries(phase TEXT NOT NULL,path TEXT NOT NULL,page INTEGER NOT NULL,
            body TEXT NOT NULL,hash TEXT NOT NULL,selected INTEGER NOT NULL,PRIMARY KEY(phase,path));
          CREATE INDEX IF NOT EXISTS entries_page ON entries(phase,page,path);
        """)
        identity, revision, access, policy, self.expired = profile_details(self.request, allow_expired=True)
        contract = {
            k: getattr(self.request, k)
            for k in (
                "repo_id",
                "repo_type",
                "revision",
                "hub_url",
                "include",
                "exclude",
                "require_files",
                "allow_html",
            )
        }
        contract.update(schema_version=1, access_identity=identity)
        if self.request.access_binding:
            contract["access_binding"] = self.request.access_binding
        old = store.get("contract")
        if old is not None and old != contract:
            raise ValueError("Hub repository/selection/access contract changed; choose a new directory")
        with db:
            if old is None:
                store.set("contract", contract)
                store.set("phase", "resolve")
            states = store.get("access", {})
            if old is None or revision != store.get("profile_revision"):
                states = {**states, **access}
            states = {**states, **self.initial_access}
            if (
                not self.expired
                and policy != "scoped"
                and (
                    self.request.retry_failed or old is not None and revision != store.get("profile_revision")
                )
            ):
                states = repaired_states(states)
            store.set("access", states)
            store.set("profile_revision", revision)
        started = time.monotonic()
        commit = store.get("commit")
        if commit is not None and (
            not isinstance(commit, str)
            or not re.fullmatch(r"[a-f0-9]{40}", commit)
            or store.get("resolved", {}).get("sha") != commit
        ):
            raise ValueError("Resolved Hub commit checkpoint changed")
        for phase in ("initial", "verify"):
            previous, number, total, total_bytes, expected_number = None, 0, 0, 0, 0
            for number, url, next_url, count, seal in db.execute(
                "SELECT number,url,next_url,count,seal FROM pages WHERE phase=? ORDER BY number", (phase,)
            ):
                self.validate_tree_read(url)
                if next_url:
                    self.validate_tree_read(next_url)
                expected_number += 1
                if number != expected_number:
                    raise ValueError("Hub page checkpoint has a gap")
                if number == 1:
                    if urlsplit(url).path != urlsplit(self.first_page()).path:
                        raise ValueError("Hub initial page checkpoint changed")
                elif url != previous:
                    raise ValueError("Hub pagination checkpoint chain changed")
                hashed, actual = hashlib.sha256(), 0
                for path, body, saved_hash, selected in db.execute(
                    "SELECT path,body,hash,selected FROM entries WHERE phase=? AND page=? ORDER BY path",
                    (phase, number),
                ):
                    item = entry(decode(body))
                    if (
                        item["path"] != path
                        or digest(body) != saved_hash
                        or selected != int(item["type"] == "file" and self.selected(path))
                    ):
                        raise ValueError("Hub entry checkpoint changed")
                    hashed.update((saved_hash + "\n").encode())
                    actual += 1
                    total_bytes += len(body.encode())
                    if time.monotonic() - started > self.request.max_validation_seconds:
                        raise ValueError("Hub checkpoint validation time bound exceeded")
                if actual != count or hashed.hexdigest() != seal:
                    raise ValueError("Hub page entry seal changed")
                previous, total = next_url, total + count
            if db.execute("SELECT count(*) FROM entries WHERE phase=?", (phase,)).fetchone()[0] != total:
                raise ValueError("Hub checkpoint has orphan entries")
            saved = store.get(phase)
            if saved is not None and (
                saved["pages"] != number
                or saved["entries"] != total
                or saved["next"] != previous
                or saved["bytes"] != total_bytes
            ):
                raise ValueError("Hub inventory cursor disagrees with committed pages")
        if store.get("phase") in (
            "download",
            "verify",
            "validate",
            "complete",
            "checksum_mismatch",
            "source_changed",
        ) and (not store.get("initial") or store.get("initial")["next"] is not None):
            raise ValueError("Hub acquisition requires a sealed initial inventory")
        if store.get("phase") in ("validate", "complete", "checksum_mismatch"):
            if not store.get("verify") or store.get("verify")["next"] is not None or self.tree_changed():
                raise ValueError("Hub completion requires matching sealed inventories")

    async def start_transport(self):
        if self.transport:
            return
        req = self.request
        policy = DiscoveryRequest(
            url=req.hub_url,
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
            max_response_bytes=req.max_response_bytes,
        )
        policy.max_requests = req.max_requests - self.requests
        policy.max_total_bytes = req.max_total_bytes - self.received
        self.transport = profile_transport(policy, Transport, self.client)
        current_id = self.transport.profile.data["id"] if self.transport.profile else None
        if current_id != self.store.get("contract")["access_identity"]:
            await self.transport.close()
            self.transport = None
            raise ValueError("Access profile identity changed during Hub collection")
        self.transport.access.states.update(self.store.get("access", {}))
        self.configure_access()
        self.robots = (
            None
            if getattr(self.transport, "local_only", False)
            else Discovery(policy, transport=self.transport)
        )

    def configure_access(self):
        t = self.transport
        source = revision_url(self.request)
        endpoints = [("GET", source.split("?")[0])]
        if self.store.get("commit"):
            endpoints.append(("GET", self.tree_url()))
        previous = t.native
        native = configure_native(
            t,
            source,
            binding=self.request.access_binding,
            adapter="hub_tree",
            resource=self.api,
            endpoints=endpoints,
        )
        binding = native.binding if native else ""
        saved = self.store.get("native_binding")
        if saved is not None and saved != binding:
            raise ValueError("Hub native source binding changed; choose a new directory")
        if saved is None and binding and self.store.get("phase") != "resolve":
            raise ValueError("Hub scoped access migration requires a new directory")
        with self.store.db:
            self.store.set("native_binding", binding)
        if native:
            if previous:
                native.attempts.update(previous.attempts)
            signing_key(t.profile, create=not getattr(t, "local_only", False))
            self.issuer = t.profile

    async def close_transport(self):
        if self.transport:
            t, self.transport = self.transport, None
            try:
                await t.close()
            finally:
                if t.native:
                    self.native_phases.update(t.native.attempts)
                self.requests += t.requests
                self.received += t.bytes
                with self.store.db:
                    self.store.set("access", t.access.states)
                    self.store.set("profile_revision", t.profile.data["revision"] if t.profile else None)

    def remaining(self):
        return self.request.max_seconds - (time.monotonic() - self.started)

    async def fetch(self, url):
        await self.start_transport()
        t = self.transport
        if getattr(t, "local_only", False):
            raise ValueError(EXPIRED)
        source = revision_url(self.request)
        if url != source:
            self.validate_tree_read(url)
        self.configure_access()
        if t.native:
            t.native.register(url, phase="revision" if url == source else "tree")
        blocked = t.access_gate(url)
        if blocked:
            raise HubStop("fetch:" + blocked)
        if (
            self.remaining() < 0.1
            or self.requests + t.requests >= self.request.max_requests
            or self.received + t.bytes >= self.request.max_total_bytes
        ):
            raise HubStop("request_byte_or_time_budget_exhausted")
        async with asyncio.timeout(self.remaining()):
            if not await self.robots.robots_allowed(url):
                raise HubStop("robots_disallow_or_unavailable")
            observation = await t.get(url, refresh=True)
        t.cache.clear()  # Page bodies are committed to SQLite, not retained for every visited URL.
        if observation.state != "accessible" or observation.truncated:
            raise HubStop("fetch:" + observation.state)
        if observation.redirects:
            raise HubStop("repository_api_redirect_requires_explicit_repository_id")
        data = decode(observation.body)
        if isinstance(data, dict) and "error" in data:
            raise HubStop("hub_api_error")
        return data, observation.headers

    async def resolve(self):
        data, _ = await self.fetch(revision_url(self.request))
        commit = data.get("sha") if isinstance(data, dict) else None
        if not isinstance(commit, str) or not re.fullmatch(r"[a-f0-9]{40}", commit):
            raise HubStop("missing_or_unsupported_resolved_commit")
        if re.fullmatch(r"[a-f0-9]{40}", self.request.revision) and commit != self.request.revision:
            raise HubStop("resolved_commit_differs_from_requested_commit")
        with self.store.db:
            self.store.set("commit", commit)
            self.store.set("resolved", {"sha": commit})
            self.store.set("phase", "initial")

    async def inventory(self, phase):
        store, db, req = self.store, self.store.db, self.request
        state = store.get(phase, {"pages": 0, "entries": 0, "bytes": 0, "next": self.first_page()})
        while state["next"]:
            if self.pages >= req.max_pages_per_run or state["pages"] >= req.max_tree_pages:
                raise HubStop("tree_page_budget_exhausted")
            url = state["next"]
            if db.execute("SELECT 1 FROM pages WHERE phase=? AND url=?", (phase, url)).fetchone():
                raise HubStop("pagination_loop")
            data, headers = await self.fetch(url)
            if not isinstance(data, list):
                raise HubStop("repository_tree_must_be_an_array")
            try:
                items = [entry(v) for v in data]
                next_url = self.next_link(headers.get("link", ""))
            except ValueError as exc:
                raise HubStop(str(exc)) from None
            if len(items) > 1000 or not items and next_url:
                raise HubStop("oversized_or_empty_nonterminal_tree_page")
            paths = {v["path"] for v in items}
            if len(paths) != len(items):
                raise HubStop("duplicate_repository_path")
            bodies = [(v, canonical(v)) for v in sorted(items, key=lambda v: v["path"])]
            size = sum(len(b.encode()) for _, b in bodies)
            if (
                state["entries"] + len(items) > req.max_entries
                or state["bytes"] + size > req.max_inventory_bytes
            ):
                raise HubStop("tree_entry_or_storage_budget_exhausted")
            if (
                next_url == url
                or next_url
                and db.execute("SELECT 1 FROM pages WHERE phase=? AND url=?", (phase, next_url)).fetchone()
            ):
                raise HubStop("pagination_loop")
            for path in paths:
                if db.execute("SELECT 1 FROM entries WHERE phase=? AND path=?", (phase, path)).fetchone():
                    raise HubStop("duplicate_repository_path_across_pages")
            number, hashed = state["pages"] + 1, hashlib.sha256()
            with db:
                for item, body in bodies:
                    hashed.update((digest(body) + "\n").encode())
                    db.execute(
                        "INSERT INTO entries VALUES (?,?,?,?,?,?)",
                        (
                            phase,
                            item["path"],
                            number,
                            body,
                            digest(body),
                            int(item["type"] == "file" and self.selected(item["path"])),
                        ),
                    )
                db.execute(
                    "INSERT INTO pages VALUES (?,?,?,?,?,?)",
                    (phase, number, url, next_url, len(items), hashed.hexdigest()),
                )
                state = {
                    "pages": number,
                    "entries": state["entries"] + len(items),
                    "bytes": state["bytes"] + size,
                    "next": next_url,
                }
                store.set(phase, state)
            self.pages += 1
        with db:
            if phase == "initial":
                store.set("phase", "download")
            else:
                changed = self.tree_changed()
                store.set("phase", "source_changed" if changed else "validate")
                if changed:
                    self.reason = "pinned_repository_inventory_changed"

    def tree_changed(self):
        db = self.store.db
        return bool(
            db.execute(
                "SELECT path,hash FROM entries WHERE phase='initial' EXCEPT SELECT path,hash FROM entries WHERE phase='verify' LIMIT 1"
            ).fetchone()
            or db.execute(
                "SELECT path,hash FROM entries WHERE phase='verify' EXCEPT SELECT path,hash FROM entries WHERE phase='initial' LIMIT 1"
            ).fetchone()
        )

    def file_item(self, value):
        prefix = "" if self.request.repo_type == "model" else self.request.repo_type + "s/"
        url = f"{self.request.hub_url}/{prefix}{self.request.repo_id}/resolve/{self.store.get('commit')}/{quote(value['path'], safe='/')}?download=true"
        return FileItem(
            url=url,
            name=value["path"],
            expected_size=value["size"],
            expected_sha256=value.get("lfs", {}).get("oid", ""),
            native_read=issue_file_read(
                self.issuer, self.store.get("native_binding"), self.request, self.store.get("commit"), value
            )
            if self.issuer
            else None,
            provenance={
                "repo_id": self.request.repo_id,
                "repo_type": self.request.repo_type,
                "commit": self.store.get("commit"),
                "entry": value,
            },
        )

    def selected_files(self):
        for (body,) in self.store.db.execute(
            "SELECT body FROM entries WHERE phase='initial' AND selected=1 ORDER BY path"
        ):
            yield entry(decode(body))

    async def collect_files(self):
        # Also validate binding/issuer identity on a resumed or completed file phase.
        await self.start_transport()
        await self.close_transport()
        if (
            self.remaining() < 0.1
            or self.requests >= self.request.max_requests
            or self.received >= self.request.max_total_bytes
        ):
            raise HubStop("request_byte_or_time_budget_exhausted")
        path = self.directory / "manifest.jsonl"
        previous = self.store.get("manifest")
        if self.expired and previous is None:
            raise ValueError("Completed Hub has no saved file manifest receipt")
        if previous is not None and path.exists():
            no_symlink(path)
            mark = file_mark(path)
            hashed = hash_file(path, deadline=time.monotonic() + self.request.max_validation_seconds)
            if (
                mark != file_mark(path)
                or path.stat().st_size != previous["bytes"]
                or hashed.hexdigest() != previous["sha256"]
            ):
                raise ValueError("Saved Hub file manifest changed")

        def manifest_rows():
            started = time.monotonic()
            for value in self.selected_files():
                if time.monotonic() - started > self.request.max_validation_seconds:
                    raise ValueError("Hub manifest validation time bound exceeded")
                yield self.file_item(value).model_dump()

        receipt = export_jsonl(path, manifest_rows(), expected=previous)
        if self.request.require_files and receipt["rows"] == 0:
            raise HubStop("no_files_match_selection")
        with self.store.db:
            self.store.set("manifest", receipt)
        values = {k: getattr(self.request, k) for k in FileBatchOptions.model_fields}
        # Documented bridge and observed Hub delivery CDN; exact hosts, anonymous clients only.
        if self.request.hub_url == "https://huggingface.co":
            values["anonymous_redirect_hosts"] = list(
                dict.fromkeys(
                    [*values["anonymous_redirect_hosts"], "cas-bridge.xethub.hf.co", "us.aws.cdn.hf.co"]
                )
            )
        values.update(
            max_requests=self.request.max_requests - self.requests,
            max_total_bytes=self.request.max_total_bytes - self.received,
            max_seconds=self.remaining(),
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
        self.files_verified = batch.get("accepted", False)
        with self.store.db:
            self.store.set("batch", batch)
            if batch.get("access"):
                self.store.set("access", batch["access"]["origin_states"])
            identity, revision, _ = profile_state(self.request, allow_expired=True)
            if identity != self.store.get("contract")["access_identity"]:
                raise ValueError("Access profile identity changed during Hub collection")
            self.store.set("profile_revision", revision)
            if batch.get("accepted") and self.store.get("phase") == "download":
                self.store.set("phase", "verify")
            elif not batch.get("accepted"):
                self.reason = "file_queue_incomplete"

    def validate_payloads(self):
        started, count, mismatches = time.monotonic(), 0, 0

        def checks():
            nonlocal count, mismatches
            for value in self.selected_files():
                item = self.file_item(value)
                path = self.directory / "downloads/files" / (item.id + ".bin")
                no_symlink(path)
                if not path.is_file():
                    raise ValueError("Selected Hub payload is missing")
                mark = file_mark(path)
                algorithm = "sha256" if "lfs" in value else "git-sha1"
                expected = value["lfs"]["oid"] if "lfs" in value else value["oid"]
                hashed = (
                    hashlib.sha256()
                    if "lfs" in value
                    else hashlib.sha1(f"blob {path.stat().st_size}\0".encode())
                )
                with path.open("rb") as stream:
                    while chunk := stream.read(CHUNK):
                        hashed.update(chunk)
                        if time.monotonic() - started > self.request.max_validation_seconds:
                            raise HubStop("payload_validation_time_budget_exhausted")
                if file_mark(path) != mark:
                    raise ValueError("Hub payload changed during source-hash verification")
                matches = hashed.hexdigest() == expected and path.stat().st_size == value["size"]
                count += 1
                mismatches += int(not matches)
                yield {
                    "path": value["path"],
                    "file": str(path),
                    "algorithm": algorithm,
                    "expected": expected,
                    "actual": hashed.hexdigest(),
                    "bytes": path.stat().st_size,
                    "matches": matches,
                }

        report = export_jsonl(self.directory / "content-verification.jsonl", checks())
        self.hashes_verified = True
        with self.store.db:
            self.store.set(
                "content_verification", {**report, "checked_files": count, "mismatches": mismatches}
            )
            self.store.set("phase", "checksum_mismatch" if mismatches else "complete")

    async def collect(self):
        self.started = time.monotonic()
        try:
            if self.store.get("phase") == "resolve":
                await self.resolve()
            if self.store.get("phase") == "initial":
                await self.inventory("initial")
            if self.store.get("phase") in ("download", "verify", "validate", "complete"):
                await self.collect_files()
            if self.store.get("phase") == "verify":
                await self.inventory("verify")
            if self.store.get("phase") in ("validate", "complete"):
                await self.close_transport()
                self.validate_payloads()
        except HubStop as exc:
            self.reason = str(exc)
        except TimeoutError:
            self.reason = "run_time_budget_exhausted"
        finally:
            await self.close_transport()
        phase = self.store.get("phase")
        batch = self.store.get("batch", {})
        inventory = export_jsonl(
            self.directory / "inventory.jsonl",
            (
                {"entry": decode(body), "selected": bool(selected)}
                for body, selected in self.store.db.execute(
                    "SELECT body,selected FROM entries WHERE phase='initial' ORDER BY path"
                )
            ),
        )
        selected = self.store.db.execute(
            "SELECT count(*) FROM entries WHERE phase='initial' AND selected=1"
        ).fetchone()[0]
        verification = self.store.get("content_verification", {})
        accepted = (
            phase == "complete"
            and self.files_verified
            and self.hashes_verified
            and batch.get("accepted", False)
            and verification.get("checked_files") == selected
            and verification.get("mismatches") == 0
        )
        report = {
            "schema_version": 1,
            **({"local_replay": True, "verification_scope": "saved_artifacts_only"} if self.expired else {}),
            "status": "complete"
            if accepted
            else phase
            if phase in ("source_changed", "checksum_mismatch")
            else "partial",
            "phase": phase,
            "accepted": accepted,
            "reason": self.reason,
            "repo_id": self.request.repo_id,
            "repo_type": self.request.repo_type,
            "requested_revision": self.request.revision,
            "commit": self.store.get("commit"),
            "coverage": "selected_files_of_pinned_paginated_repository_tree",
            "selection": {"include": self.request.include, "exclude": self.request.exclude},
            "initial_inventory": self.store.get("initial"),
            "verification_inventory": self.store.get("verify"),
            "selected_files": selected,
            "batch": batch,
            "content_verification": verification,
            "requests_this_run": self.requests,
            "response_bytes_this_run": self.received,
            "pages_this_run": self.pages,
            **(
                {
                    "native_access": {
                        "source_binding": self.store.get("native_binding"),
                        "phase_requests": dict(self.native_phases),
                    }
                }
                if self.store.get("native_binding")
                else {}
            ),
            "artifacts": {
                "inventory": inventory,
                "manifest": self.store.get("manifest"),
                "checkpoint": str(self.directory / "hub.sqlite3"),
            },
            "access": {"origin_states": self.store.get("access", {})},
            "updated_at": utcnow(),
        }
        no_symlink(self.directory / "report.json")
        atomic_write(self.directory / "report.json", json.dumps(report, indent=2))
        return report

    async def run(self):
        no_symlink(self.directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        no_symlink(self.directory / "hub.lock")
        lock = FileLock(self.directory / "hub.lock", timeout=0)
        try:
            lock.acquire()
        except LockTimeout:
            return {"status": "busy", "accepted": False, "reason": "Another process owns the Hub job"}
        try:
            if not (self.directory / "hub.sqlite3").exists() and any(
                p.name != "hub.lock" for p in self.directory.iterdir()
            ):
                raise ValueError("Choose an empty Hub output directory")
            self.store = FileStore(self.directory, "hub")
            self.initialize()
            if self.expired and self.store.get("phase") != "complete":
                raise ValueError(EXPIRED)
            return await self.collect()
        except (ValueError, OSError) as exc:
            await self.close_transport()
            child = getattr(exc, "session_metrics", {})
            exc.session_metrics = {
                "requests": self.requests + child.get("requests", 0),
                "response_bytes": self.received + child.get("response_bytes", 0),
            }
            raise
        finally:
            if self.store:
                self.store.close()
            lock.release()


async def harvest_hub(request, output, *, client=None, initial_access=None):
    if request.session_repair is not None:
        from .hub_repair import harvest_with_repair

        return await harvest_with_repair(request, output, client=client, initial_access=initial_access)
    return await HubJob(request, output, client=client, initial_access=initial_access).run()
