"""Capability-gated attachment inventory contracts and response normalization."""

from typing import Literal

from pydantic import Field

from .arcgis import integer
from .arcgis_spec import attachment_capabilities
from .models import Model


class BulkInventoryStop(Exception):
    pass


class AttachmentInventoryOptions(Model):
    inventory_strategy: Literal["per_feature", "auto", "bulk"] = "per_feature"
    max_bulk_parents: int = Field(default=100, ge=1, le=200)
    max_bulk_page_size: int = Field(default=1000, ge=1, le=10_000)
    max_bulk_pages: int = Field(default=100_000, ge=1, le=1_000_000)
    max_inventory_bytes: int = Field(default=1024**3, ge=1, le=100 * 1024**3)


def omit_inventory_defaults(value, request):
    for name, field in AttachmentInventoryOptions.model_fields.items():
        if getattr(request, name) == field.default:
            value.pop(name, None)
    return value


def metadata_contract(data, strategy):
    capabilities = attachment_capabilities(data)
    eligible = all(capabilities.values())
    if strategy == "bulk" and not eligible:
        raise BulkInventoryStop("bulk_attachment_capabilities_unavailable")
    mode = "bulk" if eligible else "per_feature"
    aliases = {}
    properties = data.get("attachmentProperties", [])
    if not isinstance(properties, list) or len(properties) > 100:
        raise BulkInventoryStop("attachment_properties_missing_or_malformed")
    for prop in properties:
        if not isinstance(prop, dict) or type(prop.get("isEnabled")) is not bool:
            raise BulkInventoryStop("attachment_property_malformed")
        if not prop["isEnabled"]:
            continue
        name, field = prop.get("name"), prop.get("fieldName")
        if not all(isinstance(v, str) and 0 < len(v) <= 300 for v in (name, field)):
            raise BulkInventoryStop("attachment_property_malformed")
        if name in aliases or field in aliases.values():
            raise BulkInventoryStop("attachment_property_alias_ambiguous")
        aliases[name] = field
    for name, field in aliases.items():
        if field != name and field in aliases:
            raise BulkInventoryStop("attachment_property_alias_ambiguous")
    maximum = data.get("maxRecordCount")
    if mode == "bulk" and (type(maximum) is not int or maximum < 1):
        raise BulkInventoryStop("bulk_attachment_page_cap_missing")
    return dict(mode=mode, capabilities=capabilities, aliases=aliases, maximum=maximum)


def normalize_info(info, aliases):
    if not isinstance(info, dict):
        raise BulkInventoryStop("attachment_info_malformed")
    value = dict(info)
    for name, field in aliases.items():
        if field not in value:
            continue
        if name in value and (value[name] != value[field] or type(value[name]) is not type(value[field])):
            raise BulkInventoryStop("attachment_property_alias_conflict")
        value[name] = value[field]
        if field != name:
            del value[field]
    # A returned signed URL is evidence, never execution authority or stable inventory identity.
    value = {k: v for k, v in value.items() if k.lower() not in {"url", "downloadurl"}}
    try:
        aid = integer(value.get("id"))
    except ValueError as exc:
        raise BulkInventoryStop("attachment_id_or_size_invalid") from exc
    if aid < 0 or type(value.get("size")) is not int or value["size"] < 0:
        raise BulkInventoryStop("attachment_id_or_size_invalid")
    value.setdefault("name", "")
    value.setdefault("contentType", "")
    return value


def groups(data, selected):
    values = data.get("attachmentGroups")
    if not isinstance(values, list) or len(values) > len(selected):
        raise BulkInventoryStop("bulk_attachment_groups_missing_or_over_bound")
    seen = set()
    for group in values:
        if not isinstance(group, dict):
            raise BulkInventoryStop("bulk_attachment_group_malformed")
        try:
            oid = integer(group.get("parentObjectId"))
        except ValueError as exc:
            raise BulkInventoryStop("bulk_attachment_parent_invalid") from exc
        if oid not in selected or oid in seen:
            raise BulkInventoryStop("bulk_attachment_parent_unselected_or_duplicate")
        seen.add(oid)
        yield oid, group


def counts(data, parents, maximum):
    expected = dict.fromkeys(parents, 0)
    for oid, group in groups(data, expected):
        count = group.get("count")
        if type(count) is not int or not 0 <= count <= maximum:
            raise BulkInventoryStop("bulk_attachment_count_invalid_or_over_bound")
        expected[oid] = count
    return expected


def page_items(data, parents, aliases):
    for oid, group in groups(data, parents):
        infos = group.get("attachmentInfos")
        if not isinstance(infos, list):
            raise BulkInventoryStop("bulk_attachment_infos_missing")
        for info in infos:
            yield oid, normalize_info(info, aliases)
