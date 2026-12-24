"""Context-aware local OpenAPI references with original member locations."""

from dataclasses import dataclass
from urllib.parse import urldefrag, urljoin

from .asyncapi_refs import Resolver, fragment, pointer


@dataclass
class Object:
    value: dict
    definition: str
    members: dict[str, str]

    def location(self, name):
        return self.members.get(name, pointer(self.definition, name))


class OpenAPIResolver(Resolver):
    def __init__(self, document, source_url):
        super().__init__(document)
        self.source_url = urldefrag(source_url)[0]
        self.v31 = str(document.get("openapi", "")).startswith("3.1.")

    def target(self, ref, at, ancestors=()):
        self.reference_steps += 1
        if self.reference_steps > 10000 or len(ancestors) >= 32:
            self.issue(at, "reference_budget")
            return None
        try:
            if isinstance(ref, str) and not ref.startswith("#"):
                url, part = urldefrag(urljoin(self.source_url, ref))
                if url != self.source_url:
                    raise ValueError("external_or_unsupported_reference")
                ref = "#" + part
            location, parts = fragment(ref)
            if location in ancestors:
                raise ValueError("reference_cycle")
            value = self.document
            for part in parts:
                if (
                    isinstance(value, list)
                    and part.isascii()
                    and part.isdecimal()
                    and (part == "0" or not part.startswith("0"))
                ):
                    value = value[int(part)]
                elif isinstance(value, dict):
                    value = value[part]
                else:
                    raise ValueError("unresolved_reference")
        except (ValueError, KeyError, IndexError, UnicodeError) as exc:
            reason = (
                str(exc)
                if isinstance(exc, ValueError) and not isinstance(exc, UnicodeError)
                else "unresolved_reference"
            )
            self.issue(at, reason, ref)
            return None
        key = (at, location)
        if key not in self.reference_keys:
            if len(self.references) < 2000:
                self.references.append({"pointer": at, "target": location})
                self.reference_keys.add(key)
            else:
                self.issue(at, "reference_inventory_limit")
        return value, location

    def object(self, value, at, *, kind="reference", ancestors=()):
        if not isinstance(value, dict):
            self.issue(at, "expected_object")
            return None
        if "$ref" not in value:
            return Object(value, at, {name: pointer(at, name) for name in value})
        found = self.target(value["$ref"], pointer(at, "$ref"), ancestors)
        if found is None:
            return None
        obj, location = found
        resolved = self.object(obj, location, kind=kind, ancestors=(*ancestors, location))
        if resolved is None:
            return None
        siblings = {name: item for name, item in value.items() if name != "$ref"}
        if kind == "path_item":
            conflicts = set(siblings) & set(resolved.value)
            if conflicts:
                self.issue(at, "path_item_reference_conflict")
                return None
            allowed = siblings
        else:
            allowed = {
                name: item
                for name, item in siblings.items()
                if self.v31 and name in {"summary", "description"}
            }
            if set(siblings) - set(allowed):
                self.issue(at, "reference_siblings_ignored")
        return Object(
            {**resolved.value, **allowed},
            resolved.definition,
            {**resolved.members, **{name: pointer(at, name) for name in allowed}},
        )
