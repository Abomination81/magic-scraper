"""Contracts and bounded imports for the shared resource frontier."""

from pathlib import Path
from typing import Literal
from urllib.parse import unquote

from pydantic import Field, field_validator, model_serializer

from .batch import no_symlink
from .batch_spec import digest, read_json
from .dataset_source import decode
from .models import DiscoveryRequest, Model
from .recipes import canonical
from .urls import normalize_url


class ResourceItem(Model):
    url: str = Field(min_length=1, max_length=8000)
    kind: Literal["page", "frame", "data", "script", "sourcemap", "sitemap", "api", "download"] = "page"
    document_url: str = Field(default="", max_length=8000)
    title: str = Field(default="", max_length=300)
    required_fields: list[str] = Field(default_factory=list, max_length=40)
    provenance: dict = Field(default_factory=dict)

    @field_validator("url", "document_url")
    @classmethod
    def valid_url(cls, value):
        if not value:
            return value
        if "[REDACTED]" in unquote(value):
            raise ValueError("Redacted resource URLs cannot be replayed; supply the original private URL")
        return normalize_url(value)

    @property
    def id(self):
        # Script-relative requests depend on the document that loaded the asset.
        return digest(canonical([self.url, self.kind, self.document_url]))


class ResourceImport(Model):
    path: str = Field(min_length=1, max_length=4000)
    kind: Literal["discovery", "pdf_links", "related_records", "resources"]
    base_url: str = Field(default="", max_length=8000)


class FrontierRequest(DiscoveryRequest):
    hub_origins: list[str] = Field(default_factory=list, max_length=30)
    tableau_origins: list[str] = Field(default_factory=list, max_length=30)

    @field_validator("hub_origins", "tableau_origins")
    @classmethod
    def valid_hub_origins(cls, values):
        from .hub_urls import hub_origin

        return list(dict.fromkeys(hub_origin(v) for v in values))

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        if not self.hub_origins:
            value.pop("hub_origins", None)
        if not self.tableau_origins:
            value.pop("tableau_origins", None)
        return value

    browser: Literal["off"] = "off"
    resources: list[ResourceItem] = Field(default_factory=list, max_length=1000)
    imports: list[ResourceImport] = Field(default_factory=list, max_length=100)
    max_resources: int = Field(default=100_000, ge=1, le=2_000_000)
    max_resources_per_run: int = Field(default=100, ge=1, le=100_000)
    max_seconds: float = Field(default=300, ge=0.01, le=86400)
    max_checkpoint_bytes: int = Field(default=1024**3, ge=1024, le=100 * 1024**3)
    max_record_bytes: int = Field(default=20_000_000, ge=1024, le=100_000_000)
    max_import_bytes: int = Field(default=1024**3, ge=128, le=100 * 1024**3)
    max_import_line_bytes: int = Field(default=2_000_000, ge=128, le=20_000_000)
    max_validation_seconds: float = Field(default=300, ge=0.01, le=86400)
    max_attempts: int = Field(default=3, ge=1, le=20)
    retry_failed: bool = False
    recover_links: bool = True
    conventional_documents: bool = True


def url_values(value, path="", depth=0):
    """Only explicit HTTP values, never regex guesses from prose or hidden credentials."""
    if depth > 30:
        raise ValueError("Related-record import nesting exceeds 30 levels")
    if isinstance(value, str) and value.startswith(("http://", "https://")):
        yield value, path
    elif isinstance(value, dict):
        for key, child in value.items():
            key = str(key).replace("~", "~0").replace("/", "~1")
            yield from url_values(child, path + "/" + key, depth + 1)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from url_values(child, path + "/" + str(index), depth + 1)


def imported_items(spec, limits):
    path = Path(spec.path).expanduser().absolute()
    no_symlink(path)
    if not path.is_file() or path.stat().st_size > limits.max_import_bytes:
        raise ValueError("Resource import missing or exceeds max_import_bytes")
    if spec.kind == "discovery":
        report, _ = read_json(path, min(limits.max_import_bytes, limits.max_record_bytes))
        graph = report.get("graph", report)
        for node in graph.get("nodes", []):
            if node.get("kind") not in ResourceItem.model_fields["kind"].annotation.__args__:
                continue
            if node.get("kind") == "api":
                operation_id = node.get("attributes", {}).get("operation_id")
                operation = next(
                    (
                        x
                        for x in report.get("api_catalog", [])
                        if (x["id"] == operation_id if operation_id else x["url"] == node["url"])
                    ),
                    {},
                )
                if (
                    not operation
                    or operation.get("method", "GET") != "GET"
                    or operation.get("unresolved")
                    or operation.get("effect") == "write"
                    or operation.get("stream") is not None
                    or operation.get("response_kind") == "stream"
                ):
                    continue
            yield ResourceItem(
                url=node["url"],
                kind=node["kind"],
                title=node.get("label", "")[:300],
                document_url=node.get("attributes", {}).get("document_url", ""),
                provenance={"node": node["id"], "evidence_ids": node.get("evidence_ids", [])},
            )
        return
    with path.open("rb") as stream:
        ordinal = 0
        while raw := stream.readline(limits.max_import_line_bytes + 1):
            ordinal += 1
            if len(raw) > limits.max_import_line_bytes:
                raise ValueError("Resource import line exceeds max_import_line_bytes")
            row = decode(raw)
            if not isinstance(row, dict):
                raise ValueError("Resource import requires JSON objects")
            if spec.kind == "resources":
                item = ResourceItem.model_validate(row)
                item.provenance = {"line": ordinal, "source": item.provenance}
                yield item
            elif spec.kind == "pdf_links":
                link = row.get("link", {})
                uri = link.get("uri", "")
                if (
                    not isinstance(uri, str)
                    or not uri
                    or ":" in uri.split("/", 1)[0]
                    and not uri.startswith(("http://", "https://"))
                ):
                    continue
                if not uri.startswith(("http://", "https://")) and not spec.base_url:
                    continue
                yield ResourceItem(
                    url=normalize_url(uri, spec.base_url),
                    provenance={
                        "line": ordinal,
                        "file": row.get("file"),
                        "page": row.get("page"),
                        "index": row.get("index"),
                        "link": link,
                    },
                )
            else:
                for url, pointer in url_values(row.get("record", row)):
                    yield ResourceItem(
                        url=url,
                        provenance={"line": ordinal, "relation": row.get("_relation"), "pointer": pointer},
                    )
