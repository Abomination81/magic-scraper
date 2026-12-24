"""Shared, bounded representation of API declarations."""

import hashlib
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .api_documents import MAX_BYTES
from .urls import clean


def sha(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class ContractSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    codec: Literal[1] = 1
    id: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_url: str = Field(max_length=8000)
    source_identity_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    response_sha256: str = Field(default="", pattern=r"^(?:[a-f0-9]{64})?$")
    text_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_base64: str = Field(max_length=((MAX_BYTES + 2) // 3) * 4)
    text_retained: bool = True
    text_representation: Literal["decoded_response_text_utf8"] = "decoded_response_text_utf8"
    syntax: Literal["json", "yaml"]
    max_operations: int = Field(ge=0, le=2000)
    max_entities: int = Field(default=2000, ge=0, le=2000)
    status: Literal["declared", "partial", "unsupported", "invalid"]
    version: str = Field(default="", max_length=100)
    title: str = Field(default="", max_length=300)
    entities: list[dict] = Field(default_factory=list, max_length=2000)
    relations: list[dict] = Field(default_factory=list, max_length=8000)
    references: list[dict] = Field(default_factory=list, max_length=2000)
    issues: list[dict] = Field(default_factory=list, max_length=512)
    issues_omitted: int = Field(default=0, ge=0)
    entities_omitted: int = Field(default=0, ge=0)
    operations_omitted: int = Field(default=0, ge=0)

    @classmethod
    def from_parser(cls, base: dict, document: dict, parser, version: str, title: str):
        if not isinstance(document.get("info"), dict):
            parser.issue("/info", "missing_info")
        return cls(
            **clean(
                {
                    **base,
                    "status": "partial" if parser.issues else "declared",
                    "version": version,
                    "title": title,
                    "entities": list(parser.entities.values()),
                    "relations": parser.relations,
                    "references": parser.references,
                    "issues": parser.issues,
                    "issues_omitted": parser.issues_omitted,
                    "entities_omitted": parser.entities_omitted,
                    "operations_omitted": parser.operations_omitted,
                }
            )
        )
