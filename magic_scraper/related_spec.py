"""Bounded native ArcGIS relationship traversal contracts."""

import re
from typing import Literal
from pydantic import Field, field_validator, model_serializer
from .arcgis import integer
from .downloads import DownloadRequest
from .models import Model
from .sessions import PrepareSessionRequest


class RelatedRequest(Model):
    capture_attachment_metadata: bool = False
    token_transport: Literal["header", "query"] = "header"
    session_repair: PrepareSessionRequest | None = None
    max_session_repairs: int = Field(default=1, ge=0, le=3)
    source_dir: str = Field(min_length=1, max_length=4000)
    depth: int = Field(default=2, ge=1, le=25)
    access_profile: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
    profiles_dir: str | None = Field(default=None, max_length=4000)
    allowed_hosts: list[str] = Field(default_factory=list, max_length=30)
    allow_private: bool = False
    respect_robots: bool = True
    retry_failed: bool = False
    delay: float = Field(default=0.1, ge=0, le=30)
    timeout: float = Field(default=30, ge=0.1, le=120)
    max_seconds: float = Field(default=1800, ge=0.1, le=86400)
    max_validation_seconds: float = Field(default=600, ge=0.01, le=86400)
    max_requests: int = Field(default=1000, ge=1, le=1_000_000)
    max_nodes_per_run: int = Field(default=1000, ge=1, le=1_000_000)
    max_nodes: int = Field(default=1_000_000, ge=1, le=100_000_000)
    max_edges: int = Field(default=5_000_000, ge=1, le=100_000_000)
    max_ranges: int = Field(default=1_000_000, ge=1, le=10_000_000)
    max_layers: int = Field(default=1000, ge=1, le=10_000)
    max_relations_per_layer: int = Field(default=1000, ge=1, le=10_000)
    max_response_bytes: int = Field(default=2_000_000, ge=1024, le=20_000_000)
    max_record_bytes: int = Field(default=2_000_000, ge=128, le=20_000_000)
    max_source_bytes: int = Field(default=20 * 1024**3, ge=1, le=10 * 1024**4)
    max_total_bytes: int = Field(default=200_000_000, ge=1024, le=10 * 1024**4)
    max_output_bytes: int = Field(default=20 * 1024**3, ge=1, le=10 * 1024**4)

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        if not self.capture_attachment_metadata:
            value.pop("capture_attachment_metadata", None)
        if self.token_transport == "header":
            value.pop("token_transport", None)
        if self.session_repair is None:
            value.pop("session_repair", None)
            if self.max_session_repairs == 1:
                value.pop("max_session_repairs", None)
        return value

    @field_validator("allowed_hosts")
    @classmethod
    def hosts(cls, values):
        return DownloadRequest.valid_hosts(values)


def layer_contract(data, max_relations, *, attachments=False):
    fields = data.get("fields")
    if not isinstance(fields, list):
        raise ValueError("Related layer fields are missing")
    candidates = [
        f.get("name")
        for f in fields
        if isinstance(f, dict) and f.get("type") in ("esriFieldTypeOID", "esriFieldTypeObjectID")
    ]
    oid = (
        data.get("objectIdField")
        or data.get("objectIdFieldName")
        or (candidates[0] if len(candidates) == 1 else None)
    )
    if not isinstance(oid, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", oid) or oid not in candidates:
        raise ValueError("Related layer needs a stable numeric object ID field")
    if (data.get("uniqueIdInfo") or {}).get("OIDFieldContainsHashValue"):
        raise ValueError("Hashed ArcGIS object IDs are unsupported")
    capabilities = data.get("capabilities", "")
    if capabilities and "query" not in {c.strip().lower() for c in capabilities.split(",")}:
        raise ValueError("Related layer does not advertise query access")
    relations = data.get("relationships")
    if not isinstance(relations, list) or len(relations) > max_relations:
        raise ValueError("Relationship inventory missing or over bound")
    seen = set()
    for relation in relations:
        if not isinstance(relation, dict):
            raise ValueError("Malformed relationship")
        rid, target = integer(relation.get("id")), integer(relation.get("relatedTableId"))
        if min(rid, target) < 0 or rid in seen:
            raise ValueError("Duplicate or invalid relationship ID")
        seen.add(rid)
    maximum = data.get("maxRecordCount")
    if type(maximum) is not int or maximum < 1:
        raise ValueError("Related layer lacks a positive maxRecordCount")
    advanced = data.get("advancedQueryCapabilities") or {}
    from .arcgis_spec import attachment_capabilities

    return {
        "oid": oid,
        "fields": fields,
        "relations": sorted(relations, key=lambda r: r["id"]),
        "name": data.get("name"),
        "geometryType": data.get("geometryType"),
        "spatialReference": (data.get("extent") or {}).get("spatialReference"),
        "hasZ": data.get("hasZ"),
        "hasM": data.get("hasM"),
        "datesInUnknownTimezone": data.get("datesInUnknownTimezone", False),
        "native_counts": advanced.get("supportsAdvancedQueryRelated") is True,
        "pagination": advanced.get("supportsQueryRelatedPagination") is True,
        "maxRecordCount": maximum,
        "edit_marker": (data.get("editingInfo") or {}).get("lastEditDate"),
        **({"attachments": attachment_capabilities(data)} if attachments else {}),
    }


def related_group(data, oid, *, count=False):
    groups = data.get("relatedRecordGroups")
    if not isinstance(groups, list) or len(groups) > 1:
        raise ValueError("Unexpected related-record groups")
    if not groups:
        return 0 if count else []
    group = groups[0]
    if not isinstance(group, dict) or integer(group.get("objectId")) != oid:
        raise ValueError("Related response has an unrequested parent ID")
    value = group.get("count" if count else "relatedRecords")
    if count:
        if type(value) is not int or value < 0:
            raise ValueError("Related count is missing or invalid")
    elif not isinstance(value, list):
        raise ValueError("Related records are missing")
    return value
