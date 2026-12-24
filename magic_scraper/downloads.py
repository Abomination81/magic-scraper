"""Bounded-memory, resumable HTTP downloads with durable integrity receipts."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import re
import time
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from filelock import FileLock, Timeout as LockTimeout
from pydantic import Field, field_validator, model_serializer

from .artifacts import atomic_write
from .collection_replay import EXPIRED, profile_transport
from .dataset_source import file_mark
from .discovery import Discovery
from .hub_access import HubFileRead, descriptor_hash
from .arcgis_access import ArcGISAttachmentRead, ArcGISGraphAttachmentRead
from .models import Model, DiscoveryRequest, utcnow
from .transport import Transport, classify
from .urls import fetch_url, normalize_url, origin, safe_url

CHUNK = 64 * 1024
CHECKPOINT = 4 * 1024 * 1024


class DownloadRequest(Model):
    access_profile: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
    profiles_dir: str | None = Field(default=None, max_length=4000)
    url: str = Field(max_length=8000)
    allowed_hosts: list[str] = Field(default_factory=list, max_length=30)
    anonymous_redirect_hosts: list[str] = Field(default_factory=list, max_length=30)
    allow_private: bool = False
    respect_robots: bool = True
    timeout: float = Field(default=30, ge=0.1, le=120)
    max_seconds: float = Field(default=300, ge=0.1, le=86400)
    max_validation_seconds: float = Field(default=600, ge=0.01, le=86400)
    max_requests: int = Field(default=20, ge=1, le=1000)
    max_bytes: int = Field(default=10 * 1024**3, ge=1, le=10 * 1024**4)
    transfer_budget: int = Field(default=10 * 1024**3, ge=1, le=10 * 1024**4)
    retries: int = Field(default=3, ge=0, le=10)
    delay: float = Field(default=0.1, ge=0, le=30)
    expected_sha256: str = ""
    allow_html: bool = False
    native_read: HubFileRead | ArcGISGraphAttachmentRead | ArcGISAttachmentRead | None = None

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        if self.native_read is None:
            value.pop("native_read", None)
        return value

    @field_validator("url")
    @classmethod
    def valid_url(cls, value):
        return fetch_url(normalize_url(value))

    @field_validator("allowed_hosts", "anonymous_redirect_hosts")
    @classmethod
    def valid_hosts(cls, values):
        return DiscoveryRequest.valid_hosts(values)

    @field_validator("expected_sha256")
    @classmethod
    def valid_hash(cls, value):
        if value and not re.fullmatch(r"[a-fA-F0-9]{64}", value):
            raise ValueError("expected_sha256 must contain 64 hexadecimal characters")
        return value.lower()


def hash_file(path: Path, count: int | None = None, *, deadline=None, additional=None):
    digest = hashlib.sha256()
    remaining = count
    with path.open("rb") as stream:
        while remaining is None or remaining > 0:
            if deadline is not None and time.monotonic() > deadline:
                raise ValueError("Download validation time budget exceeded")
            chunk = stream.read(CHUNK if remaining is None else min(CHUNK, remaining))
            if not chunk:
                break
            digest.update(chunk)
            if additional is not None:
                additional.update(chunk)
            if remaining is not None:
                remaining -= len(chunk)
    return digest


async def prefixed_chunks(prefix, iterator):
    if prefix is not None:
        yield prefix
    async for chunk in iterator:
        yield chunk


def validator(headers):
    etag = headers.get("etag", "")
    if etag:
        # If-Range cannot use a weak entity tag or a date when an entity tag
        # is available (RFC 9110 section 13.1.5).
        if re.fullmatch(r'"[\x21\x23-\x7e\x80-\xff]*"', etag):
            return {"header": "etag", "value": etag}
        return {}
    modified = headers.get("last-modified", "")
    date = headers.get("date", "")
    if modified and date:
        try:
            modified_at = parsedate_to_datetime(modified)
            response_at = parsedate_to_datetime(date)
            # RFC 9110 section 8.8.2.2 permits a client inference of strength.
            # Retain a conservative 60-second margin for unknown server clocks.
            if (
                modified_at.tzinfo
                and response_at.tzinfo
                and (response_at - modified_at).total_seconds() >= 60
            ):
                return {"header": "last-modified", "value": modified}
        except (ValueError, TypeError, OverflowError):
            pass
    return {}


class Downloader:
    def __init__(self, request: DownloadRequest, output: Path, *, client=None):
        self.request = request
        self.output = output.expanduser().absolute()
        self.part = self.output.with_name(self.output.name + ".part")
        self.manifest = self.output.with_name(self.output.name + ".download.json")
        self.lock_path = self.output.with_name(self.output.name + ".lock")
        policy = DiscoveryRequest(
            access_profile=request.access_profile,
            profiles_dir=request.profiles_dir,
            url=request.url,
            allowed_hosts=request.allowed_hosts,
            allow_private=request.allow_private,
            respect_robots=request.respect_robots,
            timeout=min(request.timeout, 60),
            delay=request.delay,
            max_requests=min(request.max_requests, 1000),
            max_response_bytes=65536,
            max_total_bytes=1_000_000,
        )
        self.transport = profile_transport(policy, Transport, client)
        self.local_only = getattr(self.transport, "local_only", False)
        self.robots = None if self.local_only else Discovery(policy, transport=self.transport)
        self.anonymous = None
        self.anonymous_robots = None
        self.receipt = {}
        self.hasher = hashlib.sha256()
        self.transferred = 0
        self.received = 0
        self.resumed_from = 0
        self.restarts = 0
        self.stream = None
        self.started = time.monotonic()
        self.error = ""

    def save(self, state=None, reason=""):
        if self.stream:
            self.stream.flush()
            os.fsync(self.stream.fileno())
            self.receipt["bytes"] = self.stream.tell()
            self.receipt["prefix_sha256"] = self.hasher.hexdigest()
        if state:
            self.receipt["status"] = state
        self.receipt.update(updated_at=utcnow(), reason=reason)
        atomic_write(self.manifest, json.dumps(self.receipt, indent=2))

    def prepare(self):
        self.output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        for path in (self.output, self.part, self.manifest, self.lock_path):
            if path.is_symlink():
                raise ValueError("Download paths must not be symbolic links")
        source_hash = hashlib.sha256(self.request.url.encode()).hexdigest()
        native_hash = descriptor_hash(self.request.native_read)
        identity = self.transport.profile.data["id"] if self.transport.profile else None
        if self.manifest.exists():
            if self.manifest.stat().st_size > 1_000_000:
                raise ValueError("Download manifest exceeds size limit")
            self.receipt = json.loads(self.manifest.read_text())
            if self.receipt.get("native_read_hash") != native_hash:
                raise ValueError("Native download contract changed; choose a new output path")
            if self.receipt.get("access_identity") != identity:
                raise ValueError("Access profile identity changed; choose a new output path")
            if self.receipt.get("schema_version") != 1 or self.receipt.get("source_hash") != source_hash:
                raise ValueError("Output belongs to a different source; choose a new output path")
            previous_expected = self.receipt.get("expected_sha256", "")
            if (
                previous_expected
                and self.request.expected_sha256
                and previous_expected != self.request.expected_sha256
            ):
                raise ValueError("Expected checksum changed; choose a new output path")
            self.receipt["expected_sha256"] = previous_expected or self.request.expected_sha256
        else:
            if self.output.exists() or self.part.exists():
                raise ValueError("Existing output has no matching manifest; choose a new output path")
            self.receipt = {
                "schema_version": 1,
                "source_hash": source_hash,
                "url": safe_url(self.request.url),
                "access_identity": identity,
                "status": "partial",
                "bytes": 0,
                "prefix_sha256": self.hasher.hexdigest(),
                "validator": {},
                "expected_sha256": self.request.expected_sha256,
                "total_bytes": None,
                "created_at": utcnow(),
                "dataset_completeness": "not_evaluated",
                **({"native_read_hash": native_hash} if native_hash else {}),
            }
            self.save()
        if self.output.exists():
            if self.receipt["status"] not in ("complete", "finalizing"):
                raise ValueError("Unrecognized existing final output; refusing to overwrite it")
            mark = file_mark(self.output)
            native = self.request.native_read
            git_hash = (
                hashlib.sha1(f"blob {native.expected_size}\0".encode())
                if isinstance(native, HubFileRead) and not native.expected_sha256
                else None
            )
            self.hasher = hash_file(
                self.output,
                deadline=time.monotonic() + self.request.max_validation_seconds,
                additional=git_hash,
            )
            if (
                file_mark(self.output) != mark
                or self.output.stat().st_size != self.receipt["bytes"]
                or self.hasher.hexdigest() != self.receipt["prefix_sha256"]
            ):
                raise ValueError("Completed output failed local integrity verification")
            if native and self.output.stat().st_size != native.expected_size:
                raise ValueError("Completed output size differs from the native file contract")
            if git_hash is not None and git_hash.hexdigest() != native.git_oid:
                raise ValueError("Completed output differs from the native Git object")
            expected = self.receipt["expected_sha256"]
            if expected and self.hasher.hexdigest() != expected:
                raise ValueError("Completed output does not match expected checksum")
            if (
                isinstance(self.request.native_read, ArcGISAttachmentRead)
                and self.receipt.get("integrity") == "expected_git_sha1_verified"
            ):
                # Older associated-file receipts used the Hub label for every native grant.
                self.receipt["integrity"] = "local_sha256_and_http_framing"
            self.save("complete")
            return True
        if self.local_only:
            if self.receipt["status"] == "complete":
                raise ValueError("Completed output is missing")
            raise ValueError(EXPIRED)
        size = self.part.stat().st_size if self.part.exists() else 0
        checkpoint = self.receipt["bytes"]
        if size < checkpoint:
            raise ValueError("Partial file is shorter than its committed checkpoint")
        if checkpoint:
            self.hasher = hash_file(self.part, checkpoint)
            if self.hasher.hexdigest() != self.receipt["prefix_sha256"]:
                raise ValueError("Partial file failed checkpoint integrity verification")
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.part, flags, 0o600)
        self.stream = os.fdopen(fd, "r+b")
        self.stream.truncate(checkpoint)  # Discard only bytes after the last durable checkpoint.
        self.stream.seek(checkpoint)
        self.resumed_from = checkpoint
        return False

    def restart(self):
        self.stream.seek(0)
        self.stream.truncate(0)
        self.hasher = hashlib.sha256()
        self.receipt.update(validator={}, total_bytes=None, final_url="")
        self.restarts += 1
        self.save("partial", "restart_required_by_server_or_missing_validator")

    def finish(self):
        self.save("partial")
        grant = self.request.native_read
        if grant:
            if self.receipt["bytes"] != grant.expected_size:
                self.save("checksum_mismatch", "Downloaded size differs from the native file contract")
                return
            if isinstance(grant, HubFileRead) and not grant.expected_sha256:
                hashed = hashlib.sha1(f"blob {grant.expected_size}\0".encode())
                with self.part.open("rb") as source:
                    while chunk := source.read(CHUNK):
                        hashed.update(chunk)
                if hashed.hexdigest() != grant.git_oid:
                    self.save("checksum_mismatch", "Downloaded bytes differ from the native Git object")
                    return
        expected = self.receipt["expected_sha256"]
        if expected and self.hasher.hexdigest() != expected:
            self.save("checksum_mismatch", "Downloaded bytes do not match the supplied SHA-256")
            return
        self.receipt["sha256"] = self.hasher.hexdigest()
        self.receipt["integrity"] = (
            "expected_sha256_verified"
            if expected
            else "expected_git_sha1_verified"
            if isinstance(grant, HubFileRead)
            else "local_sha256_and_http_framing"
        )
        self.save("finalizing")
        self.stream.close()
        self.stream = None
        os.replace(self.part, self.output)
        self.save("complete")

    def result(self):
        return {
            **self.receipt,
            "output_file": str(self.output) if self.output.exists() else None,
            "partial_file": str(self.part) if self.part.exists() else None,
            "manifest_file": str(self.manifest),
            "requests_this_run": self.transport.requests,
            "bytes_written_this_run": self.transferred,
            "body_bytes_received_this_run": self.received,
            "resumed_from": self.resumed_from,
            "restarts_this_run": self.restarts,
            "chunk_bytes": CHUNK,
            "elapsed_seconds": round(time.monotonic() - self.started, 3),
            **(
                {"local_replay": True, "verification_scope": "saved_artifacts_only"}
                if self.local_only
                else {}
            ),
            **({"native_access": self.transport.native.report()} if self.transport.native else {}),
        }

    async def run(self):
        if self.local_only and not self.manifest.exists():
            raise ValueError(EXPIRED)
        self.output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.lock_path.is_symlink():
            raise ValueError("Download lock must not be a symbolic link")
        lock = FileLock(self.lock_path, timeout=0)
        try:
            lock.acquire()
        except LockTimeout:
            await self.transport.close()
            return {"status": "busy", "reason": "Another process owns this output", "output_file": None}
        try:
            if self.request.native_read:
                self.transport.native = self.request.native_read.verify(
                    self.transport.profile, self.request.url, self.request.expected_sha256
                )
            if self.prepare():
                return self.result()
            if self.receipt["bytes"] > self.request.max_bytes:
                self.save("size_limit", "Existing partial file exceeds max_bytes")
                return self.result()
            retry_at = self.receipt.get("retry_after_at", 0)
            if retry_at > time.time():
                self.save("rate_limited", "The previous Retry-After period has not elapsed")
                return self.result()
            try:
                async with asyncio.timeout(self.request.max_seconds):
                    await self.transfer()
            except TimeoutError:
                self.save("partial", "run_time_budget_exhausted")
            except asyncio.CancelledError:
                self.save("partial", "interrupted_at_durable_checkpoint")
                raise
            return self.result()
        finally:
            if self.stream:
                self.stream.close()
            lock.release()
            if self.anonymous:
                await self.anonymous.close()
            await self.transport.close()

    async def delivery_transport(self, current):
        """Explicit CDN redirects use a separate anonymous client, never the profile's cookie jar."""
        parsed = urlsplit(current)
        source = urlsplit(self.request.url)
        if (parsed.scheme, parsed.netloc) == (
            source.scheme,
            source.netloc,
        ) or parsed.netloc not in self.request.anonymous_redirect_hosts:
            return self.transport, self.robots
        if parsed.scheme != "https" and not self.request.allow_private:
            return self.transport, self.robots
        if self.anonymous is None:
            policy = self.transport.policy.model_copy(
                update={
                    "url": current,
                    "access_profile": None,
                    "profiles_dir": None,
                    "allowed_hosts": self.request.anonymous_redirect_hosts,
                }
            )
            self.anonymous = Transport(policy)
            self.anonymous.access = self.transport.access
            self.anonymous_robots = Discovery(policy, transport=self.anonymous)
        return self.anonymous, self.anonymous_robots

    async def transfer(self):
        current = self.request.url
        redirects = set()
        failures = 0
        while self.transport.requests < self.request.max_requests:
            delivery, robots = await self.delivery_transport(current)
            access = delivery.access_gate(current)
            if access:
                self.save("blocked", "access:" + access)
                return
            if not delivery.in_scope(current) or not await delivery.public_address(current):
                self.save("blocked", "out_of_scope_or_private_address")
                return
            before_requests, before_bytes = delivery.requests, delivery.bytes
            if delivery is not self.transport:
                delivery.policy.max_requests = (
                    delivery.requests + self.request.max_requests - self.transport.requests
                )
            try:
                allowed = await robots.robots_allowed(current)
            finally:
                if delivery is not self.transport:
                    self.transport.requests += delivery.requests - before_requests
                    self.transport.bytes += delivery.bytes - before_bytes
            if not allowed:
                self.save("blocked", "robots_disallow_or_unavailable")
                return
            if self.transport.requests >= self.request.max_requests:
                break
            offset = self.stream.tell()
            old_validator = self.receipt["validator"]
            if offset and not old_validator:
                self.restart()
                offset = 0
            sent_url, _, headers = delivery.credential_request(current)
            headers = {**headers, "Accept-Encoding": "identity"}
            if offset:
                headers.update(Range=f"bytes={offset}-", **{"If-Range": old_validator["value"]})
            if self.request.delay:
                await asyncio.sleep(self.request.delay)
            self.transport.requests += 1
            if delivery.native:
                delivery.native.attempted(current)
            try:
                async with delivery.client.stream(
                    "GET", sent_url, headers=headers, follow_redirects=False, timeout=self.request.timeout
                ) as response:
                    status = response.status_code
                    self.receipt["last_http_status"] = status
                    if (
                        isinstance(self.request.native_read, ArcGISAttachmentRead)
                        and delivery is self.transport
                        and status in (498, 499)
                    ):
                        delivery.access.observe(
                            current, "authentication_required", operation=delivery.operation_key(current)
                        )
                        self.save("blocked", "access:authentication_required")
                        return
                    if status in (401, 403, 429) or response.headers.get("cf-mitigated") == "challenge":
                        access = classify(
                            status, "", response.headers.get("content-type", ""), response.headers
                        )
                        # A signed CDN URL can expire independently of the Hub session.
                        # Retrying obtains a new URL; it must not reopen a browser or pin an auth gate to that CDN.
                        if delivery is self.transport or access not in {
                            "authentication_required",
                            "forbidden",
                        }:
                            self.transport.access.observe(
                                current,
                                access,
                                response.headers,
                                operation=delivery.operation_key(current) if delivery.native else "",
                            )
                        if access == "challenge":
                            self.save("blocked", "access:challenge")
                            return
                    self.receipt["last_http_status"] = status
                    if status in (301, 302, 303, 307, 308):
                        target = response.headers.get("location")
                        if not target or len(redirects) >= 5 or current in redirects:
                            self.save("failed", "invalid_redirect_or_redirect_loop")
                            return
                        redirects.add(current)
                        target = fetch_url(normalize_url(target, current))
                        if self.request.native_read and origin(target) == origin(self.request.url):
                            try:
                                self.request.native_read.register_cache_redirect(
                                    self.transport.native, target
                                )
                            except ValueError:
                                self.save("blocked", "native_redirect_requires_new_contract")
                                return
                        elif self.request.native_read and (
                            urlsplit(target).netloc not in self.request.anonymous_redirect_hosts
                            or urlsplit(target).scheme != "https"
                            and not self.request.allow_private
                        ):
                            self.save("blocked", "native_redirect_requires_anonymous_delivery")
                            return
                        current = target
                        self.receipt["last_redirect_origin"] = origin(current)
                        continue
                    new_validator = validator(response.headers)
                    if status == 429 or (status == 503 and response.headers.get("retry-after")):
                        raw = response.headers.get("retry-after", "1")
                        try:
                            delay = (
                                float(raw)
                                if raw.isdigit()
                                else parsedate_to_datetime(raw).timestamp() - time.time()
                            )
                        except (ValueError, TypeError, OverflowError):
                            delay = 1
                        self.receipt["retry_after_at"] = time.time() + max(1, delay)
                        self.save("rate_limited", "Retry-After persisted; resume after the recorded time")
                        return
                    if status == 416:
                        match = re.fullmatch(r"bytes \*/(\d+)", response.headers.get("content-range", ""))
                        same_validator = bool(old_validator and new_validator == old_validator)
                        checksum_matches = bool(
                            self.receipt["expected_sha256"]
                            and self.hasher.hexdigest() == self.receipt["expected_sha256"]
                        )
                        if match and int(match[1]) == offset and (same_validator or checksum_matches):
                            self.receipt["total_bytes"] = offset
                            self.finish()
                        else:
                            self.save("failed", "range_not_satisfiable_without_matching_integrity_evidence")
                        return
                    if status >= 500:
                        raise httpx.HTTPStatusError(
                            "retryable_server_error", request=response.request, response=response
                        )
                    if status not in (200, 206):
                        self.save("failed", classify(status, "", response.headers.get("content-type", "")))
                        return
                    encoding = response.headers.get("content-encoding", "identity").lower()
                    if encoding not in ("", "identity"):
                        self.save(
                            "failed",
                            "Server ignored Accept-Encoding: identity; byte-resume representation is ambiguous",
                        )
                        return
                    content_type = response.headers.get("content-type", "").lower()
                    chunks = response.aiter_raw(CHUNK).__aiter__()
                    prefix = None
                    if (
                        isinstance(self.request.native_read, ArcGISAttachmentRead)
                        and delivery is self.transport
                        and "json" in content_type
                    ):
                        # Inspect one bounded error envelope before restarting/writing a saved Range prefix.
                        prefix = await anext(chunks, b"")
                        self.received += len(prefix)
                        try:
                            data = json.loads(prefix)
                        except (ValueError, UnicodeError):
                            data = None
                        error = data.get("error") if isinstance(data, dict) else None
                        if isinstance(error, dict) and error.get("code") in (498, 499):
                            delivery.access.observe(
                                current, "authentication_required", operation=delivery.operation_key(current)
                            )
                            self.save("blocked", "access:authentication_required")
                            return
                    if ("html" in content_type) and not self.request.allow_html:
                        self.save(
                            "blocked",
                            "HTML returned instead of a download; use allow_html only for an intended HTML artifact",
                        )
                        return
                    length = response.headers.get("content-length", "")
                    total = int(length) if length.isdigit() else None
                    end = None
                    if status == 206:
                        match = re.fullmatch(
                            r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("content-range", "")
                        )
                        if (
                            not match
                            or int(match[1]) != offset
                            or not (offset <= int(match[2]) < int(match[3]))
                        ):
                            self.save("failed", "invalid_or_noncontiguous_content_range")
                            return
                        end, total = int(match[2]), int(match[3])
                        if length.isdigit() and int(length) != end - offset + 1:
                            self.save("failed", "content_length_disagrees_with_range")
                            return
                        if offset and new_validator != old_validator:
                            self.save(
                                "source_changed", "Partial response validator changed; use a new output path"
                            )
                            return
                        if self.receipt["total_bytes"] is not None and total != self.receipt["total_bytes"]:
                            self.save("source_changed", "Resource length changed during a partial response")
                            return
                    elif offset:
                        self.restart()  # Server ignored Range or If-Range no longer matches.
                        offset = 0
                    if total is not None and total > self.request.max_bytes:
                        self.save("size_limit", "Server representation exceeds max_bytes")
                        return
                    previous_final = self.receipt.get("final_url")
                    refreshed_signed_delivery = delivery is self.anonymous and bool(
                        self.receipt["expected_sha256"]
                    )
                    if (
                        offset
                        and previous_final
                        and previous_final != safe_url(current if sent_url != current else str(response.url))
                        and not refreshed_signed_delivery
                    ):
                        self.save("source_changed", "Redirect destination changed during resume")
                        return
                    self.receipt.update(
                        total_bytes=total,
                        validator=new_validator,
                        final_url=safe_url(current if sent_url != current else str(response.url)),
                        content_type=content_type,
                        retry_after_at=0,
                    )
                    self.save("partial")
                    checkpoint = self.stream.tell()
                    prefix_counted = prefix is not None
                    async for chunk in prefixed_chunks(prefix, chunks):
                        if not prefix_counted:
                            self.received += len(chunk)
                        prefix_counted = False
                        if self.stream.tell() == 0:
                            looks_html = chunk.lstrip().lower().startswith((b"<!doctype html", b"<html"))
                            if looks_html or "html" in content_type:
                                state = classify(status, chunk.decode(errors="replace"), "text/html")
                                if not self.request.allow_html or state != "accessible":
                                    self.save(
                                        "blocked",
                                        state if state != "accessible" else "unexpected_html_payload",
                                    )
                                    return
                        allowed = min(
                            self.request.max_bytes - self.stream.tell(),
                            self.request.transfer_budget - self.transferred,
                        )
                        if len(chunk) > allowed:
                            if allowed > 0:
                                self.stream.write(chunk[:allowed])
                                self.hasher.update(chunk[:allowed])
                                self.transferred += allowed
                            self.save("partial", "byte_budget_exhausted")
                            return
                        if end is not None and self.stream.tell() + len(chunk) > end + 1:
                            self.save("failed", "Response exceeded declared range")
                            return
                        self.stream.write(chunk)
                        self.hasher.update(chunk)
                        self.transferred += len(chunk)
                        if self.stream.tell() - checkpoint >= CHECKPOINT:
                            self.save("partial")
                            checkpoint = self.stream.tell()
                    if end is not None and self.stream.tell() != end + 1:
                        raise httpx.ReadError("Incomplete range body")
                    if total is not None and self.stream.tell() < total:
                        self.save("partial", "server_returned_partial_range")
                        failures = 0
                        continue
                    if total is not None and self.stream.tell() != total:
                        self.save("failed", "Body length does not match Content-Length")
                        return
                    self.receipt["total_bytes"] = self.stream.tell()
                    self.finish()
                    return
            except (httpx.HTTPError, OSError) as exc:
                if isinstance(exc, OSError):
                    self.save("failed", f"local_io:{type(exc).__name__}")
                    return
                self.save("partial", f"transient_transport:{type(exc).__name__}")
                failures += 1
                if failures > self.request.retries:
                    return
                if self.transport.requests < self.request.max_requests:
                    await asyncio.sleep(min(5, 0.2 * 2 ** (failures - 1)) + random.random() * 0.1)
        self.save("partial", "request_budget_exhausted")


async def download(request: DownloadRequest, output: Path, *, client=None):
    worker = Downloader(request, output, client=client)
    try:
        return await worker.run()
    finally:
        await worker.transport.close()
