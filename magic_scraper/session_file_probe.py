"""Exact, bounded file-response contracts for scoped access-profile verification."""

import tempfile
import hashlib
from pathlib import Path
from pydantic import Field, field_validator, model_validator
from .models import Model


class FileProbe(Model):
    name: str = Field(min_length=1, max_length=1000)
    expected_prefix_hex: str = Field(default="", pattern=r"^(?:[a-f0-9]{2}){0,512}$")
    expected_sha256: str = Field(default="", pattern=r"^(?:[a-f0-9]{64})?$")
    content_types: list[str] = Field(default_factory=list, max_length=20)
    min_bytes: int = Field(default=1, ge=0, le=20000000)

    @field_validator("content_types")
    @classmethod
    def media(cls, values):
        if any("/" not in v or len(v) > 200 or ";" in v or any(c.isspace() for c in v) for v in values):
            raise ValueError("File probe content types must be bounded media types without parameters")
        return sorted(set(v.lower() for v in values))

    @model_validator(mode="after")
    def positive_contract(self):
        if not self.expected_prefix_hex and not self.expected_sha256:
            raise ValueError("File probe requires an expected byte prefix or complete SHA-256")
        return self


def verify_file_response(probe, observation, tick=lambda: None):
    from .browser_inspection import inspect_file

    spec = probe.file
    tick()
    if (
        observation.status_code != 200
        or observation.state != "accessible"
        or observation.truncated
        or observation.size != len(observation.body_bytes)
    ):
        raise ValueError("File probe requires a complete bounded HTTP 200 response")
    if hashlib.sha256(observation.body_bytes).hexdigest() != observation.content_hash:
        raise ValueError("File probe response bytes disagree with SHA-256")
    if observation.size < spec.min_bytes:
        raise ValueError("File probe response is shorter than its contract")
    media = observation.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if spec.content_types and media not in spec.content_types:
        raise ValueError("File probe content type did not match")
    if spec.expected_prefix_hex and not observation.body_bytes.startswith(
        bytes.fromhex(spec.expected_prefix_hex)
    ):
        raise ValueError("File probe byte prefix did not match")
    if spec.expected_sha256 and observation.content_hash != spec.expected_sha256:
        raise ValueError("File probe complete SHA-256 did not match")
    with tempfile.TemporaryDirectory(prefix="magic-file-probe-") as directory:
        path = Path(directory) / "body"
        with path.open("xb") as stream:
            path.chmod(0o600)
            stream.write(observation.body_bytes)
        check = inspect_file(
            path,
            dict(scheme="http", name=spec.name, sha256=observation.content_hash, bytes=observation.size),
            tick=tick,
        )
        if not check["eligible"]:
            raise ValueError("File probe content rejected: " + check["classification"])
    return dict(
        response_kind="file", bytes=observation.size, content_type=media, body_inspection=check["body"]
    )
