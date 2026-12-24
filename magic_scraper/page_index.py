"""Candidate index for the fixed product selectors on an unmodified HTML subtree."""

from __future__ import annotations

from collections import defaultdict
from functools import lru_cache
import re

from bs4 import Tag
from soupsieve import compile as compile_css


@lru_cache(maxsize=64)
def _anchors(css: str) -> tuple[tuple[str, str | re.Pattern], ...]:
    """Use only necessary conditions on the subject of each selector alternative."""
    keys = []
    try:
        for subject in compile_css(css).selectors:
            if subject.ids:
                keys.append(("id", subject.ids[0]))
            elif subject.classes:
                keys.append(("class", subject.classes[0]))
            elif subject.attributes and not subject.attributes[0].inverse:
                attribute = subject.attributes[0]
                if attribute.attribute == "class" and attribute.pattern is not None:
                    keys.append(("class_pattern", attribute.pattern))
                elif attribute.attribute in ("class", "id"):
                    return ()
                else:
                    keys.append(("attr", attribute.attribute))
            elif subject.tag and subject.tag.name != "*":
                keys.append(("tag", subject.tag.name))
            else:
                return ()
    except (AttributeError, TypeError, IndexError):
        # Selector introspection is optional. An unfamiliar SoupSieve layout uses normal selection.
        return ()
    return tuple(keys)


class ProductIndex:
    """Index descendants once. SoupSieve still decides matches, including ancestor relations."""

    def __init__(self, scope: Tag):
        self.scope = scope
        self.nodes = scope.find_all(True)
        # Avoid a second large allocation on unusually large or attribute-heavy trees.
        self.enabled = len(self.nodes) <= 50_000 and not scope._is_xml
        if not self.enabled:
            return
        self.by_key = defaultdict(list)
        self.class_names = defaultdict(list)
        for position, tag in enumerate(self.nodes):
            attrs = tag.attrs
            self.by_key["tag", tag.name].append(position)
            if "id" in attrs:
                self.by_key["id", attrs["id"]].append(position)
            classes = attrs.get("class", ())
            if isinstance(classes, str):
                classes = classes.split()
            if classes:
                self.class_names[" ".join(classes)].append(position)
            for token in classes:
                self.by_key["class", token].append(position)
            for name in attrs:
                if name not in ("class", "id"):
                    self.by_key["attr", name].append(position)

    def select(self, css: str, *, limit: int) -> list[Tag]:
        keys = _anchors(css)
        if not keys or not self.enabled:
            return self.scope.select(css, limit=limit)
        positions = set()
        for key in keys:
            kind, value = key
            if kind == "class_pattern":
                for name, indices in self.class_names.items():
                    if value.match(name):
                        positions.update(indices)
            else:
                positions.update(self.by_key.get(key, ()))
        matcher = compile_css(css)
        found = []
        for i in sorted(positions):
            if matcher.match(self.nodes[i]):
                found.append(self.nodes[i])
                if len(found) == limit:
                    break
        return found
