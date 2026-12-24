"""Private issuance of exact repository-file reads; public manifests carry sealed descriptors."""

import hashlib
import hmac
import re
import secrets
from typing import Literal
from urllib.parse import parse_qsl, quote, urlsplit

from pydantic import Field, model_validator

from .credentials import canonical, fingerprint
from .models import Model
from .native_access import NativeAccess
from .urls import fetch_url, normalize_url, origin


def revision_url(request):
    return f"{request.hub_url}/api/{request.repo_type}s/{request.repo_id}/revision/{quote(request.revision, safe='')}?expand=sha"


def signing_key(profile, *, create=False):
    key = profile.data.get("native_file_signing_key")
    if key is None and create:
        key = profile.data["native_file_signing_key"] = secrets.token_hex(32)
        profile.dirty = True
    if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key):
        raise ValueError("Native file signing material is unavailable")
    try:
        return bytes.fromhex(key)
    except ValueError:
        raise ValueError("Native file signing material is invalid") from None


class HubFileRead(Model):
    kind: Literal["hub_file_v1"] = "hub_file_v1"
    profile_identity: str = Field(min_length=1, max_length=200)
    source_binding: str = Field(pattern=r"^[a-f0-9]{64}$")
    hub_url: str
    repo_id: str
    repo_type: Literal["dataset", "model", "space"]
    revision: str
    commit: str = Field(pattern=r"^[a-f0-9]{40}$")
    path: str = Field(min_length=1, max_length=2000)
    expected_size: int = Field(ge=0, le=10 * 1024**4, strict=True)
    git_oid: str = Field(pattern=r"^[a-f0-9]{40}$")
    expected_sha256: str = Field(default="", pattern=r"^(?:[a-f0-9]{64})?$")
    seal: str = Field(default="", pattern=r"^(?:[a-f0-9]{64})?$")

    @model_validator(mode="after")
    def valid_resource(self):
        # Use the same canonical repository/path validation as inventory ingestion.
        from .hub import HubRequest, entry

        HubRequest(
            repo_id=self.repo_id, repo_type=self.repo_type, revision=self.revision, hub_url=self.hub_url
        )
        if self.hub_url != origin(normalize_url(self.hub_url)):
            raise ValueError("Native file Hub origin must be canonical")
        entry({"type": "file", "path": self.path, "oid": self.git_oid, "size": self.expected_size})
        return self

    def file_url(self):
        prefix = "" if self.repo_type == "model" else self.repo_type + "s/"
        return f"{self.hub_url}/{prefix}{self.repo_id}/resolve/{self.commit}/{quote(self.path, safe='/')}?download=true"

    def cache_path(self):
        return f"{self.hub_url}/api/resolve-cache/{self.repo_type}s/{self.repo_id}/{self.commit}/{quote(self.path, safe='/')}"

    def signed_value(self):
        return self.model_dump(exclude={"seal"})

    def verify(self, profile, url, expected_sha256):
        if not profile or profile.data["id"] != self.profile_identity:
            raise ValueError("Native file profile identity differs")
        expected = hmac.new(
            signing_key(profile), canonical(self.signed_value()).encode(), hashlib.sha256
        ).hexdigest()
        if not self.seal or not hmac.compare_digest(self.seal, expected):
            raise ValueError("Native file descriptor integrity verification failed")
        if fetch_url(normalize_url(url)) != self.file_url() or expected_sha256 != self.expected_sha256:
            raise ValueError("Download differs from its native file contract")
        source = revision_url(self)
        native = NativeAccess(
            profile,
            self.source_binding,
            source,
            "GET",
            None,
            adapter="hub_file",
            resource=f"{self.hub_url}/{self.repo_type}/{self.repo_id}/{self.commit}/{self.path}",
            endpoints=[("GET", self.file_url().split("?")[0]), ("GET", self.cache_path())],
        )
        native.register(url, phase="file")
        return native

    def register_cache_redirect(self, native, url):
        url = fetch_url(normalize_url(url))
        parsed = urlsplit(url)
        pairs = parse_qsl(parsed.query, keep_blank_values=True)
        params = dict(pairs)
        if (
            url.split("?")[0] != self.cache_path()
            or len(params) != len(pairs)
            or set(params) - {"download", "etag"}
            or params.get("download", "true") != "true"
            or params.get("etag") != '"' + (self.expected_sha256 or self.git_oid) + '"'
        ):
            raise ValueError("Native file redirect differs from its pinned content")
        native.register(url, phase="file_cache")


def issue_file_read(profile, binding, request, commit, value):
    grant = HubFileRead(
        profile_identity=profile.data["id"],
        source_binding=binding,
        hub_url=request.hub_url,
        repo_id=request.repo_id,
        repo_type=request.repo_type,
        revision=request.revision,
        commit=commit,
        path=value["path"],
        expected_size=value["size"],
        git_oid=value["oid"],
        expected_sha256=value.get("lfs", {}).get("oid", ""),
    )
    grant.seal = hmac.new(
        signing_key(profile), canonical(grant.signed_value()).encode(), hashlib.sha256
    ).hexdigest()
    return grant


def descriptor_hash(grant):
    return fingerprint(grant.model_dump()) if grant else None
