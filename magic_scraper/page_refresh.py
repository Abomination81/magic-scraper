"""Private, bounded snapshots of public documents. Every reuse requires a matching HTTP 304."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from email.utils import format_datetime, parsedate_to_datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import parse_qsl, unquote, urlsplit

from filelock import FileLock
import httpx

from .models import Observation
from .urls import SECRET

MAX_BODY = 4 * 1024 * 1024
MAX_METADATA = 8192
_DIGEST_SIZE = hashlib.sha256().digest_size
MAX_ENTRIES = 256
MAX_BYTES = 64 * 1024 * 1024
_VARIANTS = {"accept", "accept-language", "accept-encoding", "user-agent"}
_DOCUMENTS = {
    "text/html",
    "application/xhtml+xml",
    "text/plain",
    "application/json",
    "text/xml",
    "application/xml",
    "application/rss+xml",
    "application/atom+xml",
    "text/csv",
    "text/tab-separated-values",
    "application/csv",
    "application/x-ndjson",
}
_METADATA = {"content-type", "etag", "last-modified", "link"}
_PRIVATE = re.compile(
    r"(?:^|[^a-z0-9])(?:auth|oauth2?|bearer|jwt|key|sig|sid|login|logout|sign[-_]?in|"
    r"account|password|reset|invite|private|csrf|xsrf)(?:$|[^a-z0-9])|[a-z0-9_-]{32,}|@",
    re.I,
)
_QUERY_FIELDS = {
    "page",
    "p",
    "page_size",
    "pagesize",
    "per_page",
    "limit",
    "offset",
    "start",
    "size",
    "sort",
    "order",
    "lang",
    "locale",
    "format",
    "category",
    "id",
    "v",
    "year",
}


def _public_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        path = unquote(parts.path)
        if (
            parts.scheme not in ("", "http", "https")
            or parts.fragment
            or parts.username is not None
            or path.lower() == "/robots.txt"
            or SECRET.search(path)
            or _PRIVATE.search(path)
            or any(c in path for c in "%;=?#")
        ):
            return False
        return all(
            name.lower() in _QUERY_FIELDS and re.fullmatch(r"[a-zA-Z0-9._~-]{0,31}", value)
            for name, value in parse_qsl(parts.query, keep_blank_values=True, max_num_fields=32)
        )
    except ValueError:
        return False


def _key(client: httpx.AsyncClient, url: str) -> str | None:
    # Only the ordinary httpx path has a predictable final request. Unknown headers
    # include custom credential schemes, ranges and caller-supplied preconditions.
    if (
        type(client) is not httpx.AsyncClient
        or client.auth is not None
        or client.cookies
        or client.params
        or any(client.event_hooks.values())
        or not _public_url(url)
    ):
        return None
    return _fingerprint(client.build_request("GET", url), {})


def _fingerprint(request: httpx.Request, added: dict[str, str]) -> str | None:
    # Verify the actual exchange against the preflight, including the exact
    # condition we supplied. Never persist request headers or the target URL.
    headers = request.headers.copy()
    for name, value in added.items():
        if headers.pop(name, None) != value:
            return None
    if request.method != "GET" or set(headers) - _VARIANTS - {"host", "connection"}:
        return None
    if headers.get("host") != request.url.netloc.decode("ascii"):
        return None
    identity = [str(request.url), headers.multi_items()]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _public_response(headers: httpx.Headers) -> bool:
    if set(headers) & {
        "set-cookie",
        "set-cookie2",
        "www-authenticate",
        "proxy-authenticate",
        "authentication-info",
        "content-range",
        "content-disposition",
        "location",
        "cf-mitigated",
        "retry-after",
    }:
        return False
    for directive in headers.get_list("cache-control", split_commas=True):
        if directive.partition("=")[0].strip().lower() in {"private", "no-store"}:
            return False
    return all(name.lower() in _VARIANTS for name in headers.get_list("vary", split_commas=True))


def _valid_metadata(headers: dict[str, str]) -> bool:
    if not isinstance(headers, dict) or headers.keys() - _METADATA:
        return False
    if any(not isinstance(v, str) or not v.isascii() or not v.isprintable() for v in headers.values()):
        return False
    if sum(map(len, headers.values())) > MAX_METADATA:
        return False
    if headers.get("content-type", "").partition(";")[0].strip().lower() not in _DOCUMENTS:
        return False
    if "link" in headers:
        links = re.findall(r"<([^>]*)>", headers["link"])
        if not links or not all(_public_url(link) for link in links):
            return False
    if "etag" in headers and not re.fullmatch(r'(?:W/)?"[!#-~]{0,512}"', headers["etag"]):
        return False
    if "last-modified" in headers:
        value = headers["last-modified"]
        try:
            if len(value) != 29 or format_datetime(parsedate_to_datetime(value), usegmt=True) != value:
                return False
        except (TypeError, ValueError, OverflowError):
            return False
    return "etag" in headers or "last-modified" in headers


@dataclass(frozen=True)
class _Entry:
    headers: dict[str, str]
    body: bytes


@dataclass(frozen=True)
class Validation:
    path: Path
    version: tuple | None
    entry: _Entry | None
    headers: dict[str, str]


def _check_root(root: Path) -> None:
    if root.is_symlink() or any(parent.is_symlink() for parent in root.parents):
        raise OSError("Unsafe refresh directory")
    if root.exists():
        info = root.stat()
        if not stat.S_ISDIR(info.st_mode) or (
            os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077)
        ):
            raise OSError("Expected a private refresh directory")


def _version(path: Path) -> tuple | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("Unsafe refresh file")
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size


def _read(path: Path, cap: int) -> Validation:
    _check_root(path.parent)
    version = _version(path)
    headers = {"Cache-Control": "no-cache"}
    miss = Validation(path, version, None, headers)
    cap = min(MAX_BODY, cap)
    if version is None or version[-1] > _DIGEST_SIZE + MAX_METADATA + 1 + cap:
        return miss
    with open(path, "rb", opener=lambda p, f: os.open(p, f | getattr(os, "O_NOFOLLOW", 0))) as stream:
        checksum = stream.read(_DIGEST_SIZE)
        metadata = stream.readline(MAX_METADATA + 1)
        body = stream.read(cap + 1)
    if not metadata.endswith(b"\n") or not body or len(body) > cap:
        return miss
    if checksum != hashlib.sha256(path.stem.encode() + metadata + body).digest():
        return miss
    try:
        saved = json.loads(metadata)
    except (ValueError, RecursionError):
        return miss
    if not _valid_metadata(saved):
        return miss
    if "etag" in saved:
        headers["If-None-Match"] = saved["etag"]
    else:
        headers["If-Modified-Since"] = saved["last-modified"]
    return Validation(path, version, _Entry(saved, body), headers)


def _commit(validation: Validation, entry: _Entry | None) -> bool:
    """Serialize eviction and replacement, never hold the writer lock over HTTP."""
    path = validation.path
    root = path.parent
    _check_root(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_root(root)
    lock = root / ".lock"
    _version(lock)
    with FileLock(lock, mode=0o600, timeout=1):
        # A late response must not replace or invalidate another writer's newer snapshot.
        if _version(path) != validation.version:
            return False
        if entry is None:
            path.unlink(missing_ok=True)
            return True
        metadata = json.dumps(entry.headers, sort_keys=True).encode() + b"\n"
        size = _DIGEST_SIZE + len(metadata) + len(entry.body)
        if len(metadata) > MAX_METADATA + 1 or size > MAX_BYTES:
            path.unlink(missing_ok=True)
            return False
        others = []
        for other in root.glob("*.page"):
            if other != path and re.fullmatch("[0-9a-f]{64}", other.stem):
                info = other.lstat()
                others.append((info.st_mtime_ns, info.st_size, other))
        others.sort(reverse=True)
        total = size + sum(s for _, s, _ in others)
        while others and (len(others) >= MAX_ENTRIES or total > MAX_BYTES):
            _, old_size, old = others.pop()
            old.unlink()
            total -= old_size
        pending = root / ".pending"
        pending.unlink(missing_ok=True)
        try:
            with open(pending, "xb", opener=lambda p, f: os.open(p, f, 0o600)) as stream:
                stream.write(hashlib.sha256(path.stem.encode() + metadata + entry.body).digest())
                stream.write(metadata)
                stream.write(entry.body)
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)
        return True


class PageRefresh:
    def __init__(self):
        from . import keychain_results

        self.root = keychain_results.ROOT.parent / "page-refresh-v1"
        self.conditional_requests = 0
        self.not_modified = 0
        self.reused_bytes = 0
        self.stored = 0
        self.errors = 0

    def stats(self) -> dict[str, int | bool]:
        return dict(
            enabled=True,
            conditional_requests=self.conditional_requests,
            not_modified=self.not_modified,
            reused_bytes=self.reused_bytes,
            stored=self.stored,
            errors=self.errors,
        )

    async def prepare(self, client: httpx.AsyncClient, url: str, cap: int) -> Validation | None:
        key = _key(client, url)
        if not key:
            return None
        try:
            validation = await asyncio.to_thread(_read, self.root / f"{key}.page", cap)
        except OSError:
            self.errors += 1
            return None
        # A concurrent request could have installed cookies while the file was read.
        if _key(client, url) != key:
            return None
        if validation.entry:
            self.conditional_requests += 1
        return validation

    async def finish(
        self,
        validation: Validation,
        response: httpx.Response,
        result: Observation,
        raw: bytes,
        retain_bytes: bool,
        cap: int,
    ) -> None:
        previous = validation.entry
        public = (
            _public_response(response.headers)
            and _fingerprint(response.request, validation.headers) == validation.path.stem
        )
        entry = None
        if result.status_code == 304:
            if (
                public
                and previous
                and not result.size
                and not result.truncated
                and len(previous.body) <= cap
                and all(result.headers.get(k, v) == v for k, v in previous.headers.items() if k != "link")
                and _valid_metadata(previous.headers | result.headers)
            ):
                entry = _Entry(previous.headers | result.headers, previous.body)
                stored = httpx.Response(
                    200, headers=entry.headers, default_encoding=response.default_encoding
                )
                result.headers = entry.headers
                result.body = entry.body.decode(stored.encoding or "utf-8", errors="replace")
                result.body_bytes = entry.body if retain_bytes else b""
                result.status_code = 200
                result.size = len(entry.body)
                result.content_hash = hashlib.sha256(entry.body).hexdigest()
                self.not_modified += 1
                self.reused_bytes += result.size
            else:
                self.errors += 1
                result.state, result.error = "invalid_revalidation", "Unusable HTTP 304"
        elif (
            public
            and result.status_code == 200
            and result.state == "accessible"
            and 0 < len(raw) <= MAX_BODY
            and _valid_metadata(result.headers)
        ):
            entry = _Entry(result.headers, raw)
        if (entry is not None and entry == previous) or (entry is None and validation.version is None):
            return
        try:
            if await asyncio.to_thread(_commit, validation, entry) and entry is not None:
                self.stored += 1
        except OSError:
            self.errors += 1
