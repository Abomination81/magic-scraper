"""Local declaration references and bounded, branch-aware schema observations."""

import re
from urllib.parse import unquote


def pointer(parent, key):
    return parent + "/" + str(key).replace("~", "~0").replace("/", "~1")


def fragment(ref):
    if not isinstance(ref, str) or len(ref) > 8000 or not ref.startswith("#"):
        raise ValueError("external_or_unsupported_reference")
    if re.search(r"%(?![0-9A-Fa-f]{2})", ref):
        raise ValueError("invalid_reference_fragment")
    value = unquote(ref[1:], errors="strict")
    if value and not value.startswith("/") or re.search(r"~(?![01])", value):
        raise ValueError("invalid_reference_pointer")
    parts = [] if not value else [part.replace("~1", "/").replace("~0", "~") for part in value[1:].split("/")]
    return "".join(pointer("", part) for part in parts), parts


class Resolver:
    def __init__(self, document):
        self.document = document
        self.issues, self.references = [], []
        self.issue_keys, self.reference_keys = set(), set()
        self.reference_steps = self.schema_visits = self.issues_omitted = 0

    def issue(self, at, reason, ref=""):
        item = {"pointer": at[:8000], "reason": reason}
        if ref:
            item["reference"] = str(ref)[:8000]
        key = tuple(item.items())
        if key not in self.issue_keys:
            if len(self.issues) >= 512:
                self.issues_omitted += 1
                return
            self.issue_keys.add(key)
            self.issues.append(item)

    def resolve(self, value, at, *, ancestors=()):
        seen = set(ancestors)
        for _ in range(32):
            if not isinstance(value, dict) or "$ref" not in value:
                return value, at
            self.reference_steps += 1
            if self.reference_steps > 10000:
                self.issue(at, "reference_budget")
                return None, at
            ref = value["$ref"]
            try:
                target, parts = fragment(ref)
                if target in seen:
                    raise ValueError("reference_cycle")
                found = self.document
                for part in parts:
                    if isinstance(found, list) and re.fullmatch(r"0|[1-9][0-9]*", part):
                        found = found[int(part)]
                    elif isinstance(found, dict):
                        found = found[part]
                    else:
                        raise ValueError("unresolved_reference")
            except (ValueError, KeyError, IndexError, UnicodeError) as exc:
                reason = (
                    str(exc)
                    if isinstance(exc, ValueError) and not isinstance(exc, UnicodeError)
                    else "unresolved_reference"
                )
                self.issue(at, reason, ref)
                return None, at
            if len(value) > 1:
                self.issue(at, "reference_siblings_ignored", ref)
            key = (at, target)
            if key not in self.reference_keys:
                if len(self.references) < 2000:
                    self.references.append({"pointer": at, "target": target})
                    self.reference_keys.add(key)
                else:
                    self.issue(at, "reference_inventory_limit")
            seen.add(target)
            value, at = found, target
        self.issue(at, "reference_depth")
        return None, at

    def mapping(self, value, at):
        if not isinstance(value, dict):
            self.issue(at, "expected_mapping")
            return
        for key, item in value.items():
            if len(key) > 1000:
                self.issue(at, "identifier_length_limit")
                continue
            yield key, item

    def schema(self, value, at, schema_format="", *, field_limit=128):
        rows, truncated = [], False
        if isinstance(value, dict) and "schemaFormat" in value:
            schema_format = value.get("schemaFormat")
            value, at = value.get("schema"), pointer(at, "schema")
        schema_format = schema_format or "application/vnd.aai.asyncapi+json"
        base = schema_format.split(";", 1)[0].lower() if isinstance(schema_format, str) else ""
        if base not in {
            "application/vnd.aai.asyncapi",
            "application/vnd.aai.asyncapi+json",
            "application/vnd.aai.asyncapi+yaml",
            "application/schema+json",
            "application/schema+yaml",
            "application/schema",
        }:
            self.issue(at, "unsupported_schema_format")
            return {"format": str(schema_format)[:300], "fields": [], "truncated": False, "supported": False}

        def walk(item, source, path, depth, branches, required, ancestors, tokens):
            nonlocal truncated
            self.schema_visits += 1
            if (
                self.schema_visits > 20000
                or depth > 8
                or len(path) > 1000
                or len(source) > 8000
                or len(rows) >= field_limit
            ):
                truncated = True
                return
            item, resolved = self.resolve(item, source, ancestors=ancestors)
            if item is None:
                return
            if isinstance(item, bool):
                rows.append(
                    {
                        "path": path,
                        "path_segments": tokens,
                        "schema_pointer": resolved,
                        "allowed": item,
                        "branches": branches,
                        "required_in_parent": required,
                    }
                )
                return
            if not isinstance(item, dict):
                self.issue(source, "expected_schema")
                return
            types = item.get("type", [])
            types = [types] if isinstance(types, str) else types
            if not isinstance(types, list) or any(not isinstance(t, str) for t in types):
                self.issue(resolved, "invalid_schema_type")
                types = []
            rows.append(
                {
                    "path": path,
                    "path_segments": tokens,
                    "schema_pointer": resolved,
                    "types": types[:10],
                    "format": str(item.get("format", ""))[:300],
                    "required_in_parent": required,
                    "branches": branches,
                    "nullable": "null" in types or item.get("nullable") is True,
                }
            )
            ancestry = (*ancestors, resolved)
            required_names = item.get("required", [])
            if not isinstance(required_names, list) or any(not isinstance(k, str) for k in required_names):
                self.issue(resolved, "invalid_required_names")
                required_names = []
            if "properties" in item:
                for name, child in self.mapping(item["properties"], pointer(resolved, "properties")):
                    if len(rows) >= field_limit or self.schema_visits >= 20000:
                        truncated = True
                        break
                    walk(
                        child,
                        pointer(pointer(resolved, "properties"), name),
                        pointer(path, name),
                        depth + 1,
                        branches,
                        name in required_names,
                        ancestry,
                        [*tokens, {"property": name}],
                    )
            for keyword in ("allOf", "anyOf", "oneOf", "prefixItems"):
                children = item.get(keyword, [])
                if not isinstance(children, list):
                    self.issue(resolved, "invalid_schema_alternatives")
                    continue
                for index, child in enumerate(children):
                    if len(rows) >= field_limit or self.schema_visits >= 20000:
                        truncated = True
                        break
                    branch = {
                        "keyword": keyword,
                        "index": index,
                        "pointer": pointer(pointer(resolved, keyword), index),
                    }
                    tuple_item = keyword == "prefixItems"
                    walk(
                        child,
                        branch["pointer"],
                        pointer(path, index) if tuple_item else path,
                        depth + 1,
                        [*branches, branch],
                        False if tuple_item else required,
                        ancestry,
                        [*tokens, {"array_index": index}] if tuple_item else tokens,
                    )
            if "items" in item:
                children = item["items"] if isinstance(item["items"], list) else [item["items"]]
                for index, child in enumerate(children):
                    if len(rows) >= field_limit or self.schema_visits >= 20000:
                        truncated = True
                        break
                    source = pointer(resolved, "items")
                    if isinstance(item["items"], list):
                        source = pointer(source, index)
                    tuple_item = isinstance(item["items"], list)
                    walk(
                        child,
                        source,
                        pointer(path, index) if tuple_item else path + "/*",
                        depth + 1,
                        branches,
                        False,
                        ancestry,
                        [*tokens, {"array_index": index} if tuple_item else {"array_items": True}],
                    )
            for keyword in ("additionalProperties", "contains", "not", "if", "then", "else"):
                if keyword in item:
                    dynamic = keyword in ("additionalProperties", "contains")
                    branch = {"keyword": keyword, "pointer": pointer(resolved, keyword)}
                    walk(
                        item[keyword],
                        branch["pointer"],
                        path + "/*" if dynamic else path,
                        depth + 1,
                        [*branches, branch],
                        False if dynamic else required,
                        ancestry,
                        [*tokens, {keyword: True}] if dynamic else tokens,
                    )
            for keyword in ("patternProperties", "dependentSchemas"):
                if keyword not in item:
                    continue
                for name, child in self.mapping(item[keyword], pointer(resolved, keyword)):
                    if len(rows) >= field_limit or self.schema_visits >= 20000:
                        truncated = True
                        break
                    dynamic = keyword == "patternProperties"
                    branch = {
                        "keyword": keyword,
                        "name": name,
                        "pointer": pointer(pointer(resolved, keyword), name),
                    }
                    walk(
                        child,
                        branch["pointer"],
                        path + "/*" if dynamic else path,
                        depth + 1,
                        [*branches, branch],
                        False if dynamic else required,
                        ancestry,
                        [*tokens, {"property_pattern": name}] if dynamic else tokens,
                    )

        walk(value, at, "", 0, [], False, (), [])
        if truncated:
            self.issue(at, "schema_summary_limit")
        return {
            "format": schema_format,
            "fields": rows,
            "truncated": truncated,
            "supported": True,
            "path_format": "JSON Pointer display with /* placeholders; path_segments preserves literal properties and array/conditional selectors",
        }
