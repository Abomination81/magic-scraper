"""Validate and compile a page request before allocating transport or browser resources."""

from __future__ import annotations

import re
from dataclasses import InitVar, dataclass, field

from ..discovery import WRITE
from ..keychain_results import run_path
from ..models import DiscoveryRequest
from ..page_extract import selectors
from ..page_sniper import parse_want_schema
from ..tableau_spec import TableauQuery, is_view
from ..urls import normalize_url


def _validate_actions(actions: list[dict[str, str]] | None) -> list[dict[str, str]]:
    if not actions:
        return []
    if len(actions) > 10:
        raise ValueError("Supply at most 10 browser actions")
    validated = []
    for item in actions:
        if not isinstance(item, dict):
            raise ValueError("Each action must be an object with kind and selector")
        kind = str(item.get("kind", "")).strip().lower()
        selector = str(item.get("selector", "")).strip()
        value = str(item.get("value", ""))
        if kind not in ("click", "fill", "select", "wait_for"):
            raise ValueError("Action kind must be click, fill, select, or wait_for")
        if not (1 <= len(selector) <= 512):
            raise ValueError("Action selector must contain 1–512 characters")
        if kind in ("fill", "select") and len(value) > 500:
            raise ValueError("Action value must be at most 500 characters")
        validated.append({"kind": kind, "selector": selector, "value": value})
    return validated


@dataclass(slots=True, kw_only=True)
class PagePlan:
    request: DiscoveryRequest
    row: str
    fields: dict[str, str] | None
    row_path: str | None
    next_selector: InitVar[str]
    htmx: bool
    tableau: TableauQuery | None
    wait_for: str
    scrolls: int
    force_render: bool
    allowed_read_posts: InitVar[list[str] | None]
    want: InitVar[dict[str, str] | list[str] | None]
    normalize: bool
    actions: InitVar[list[dict[str, str]] | None]
    since_run: str
    key_field: str
    expected_total: int | None
    required_fields: list[str] | None
    fast_css: bool
    strict: bool
    field_paths: dict[str, str] | None
    nullable_fields: list[str] | None
    use_memory: InitVar[bool]
    revalidate: bool
    replacement_url: str = ""
    replacement_sku: str = ""
    expected_gtin: str = ""

    want_schema: dict[str, str] = field(init=False)
    validated_actions: list[dict[str, str]] = field(init=False)
    allowed_posts: set[str] = field(init=False)
    selection: tuple = field(init=False)
    remember_api: bool = field(init=False)

    def __post_init__(self, next_selector, allowed_read_posts, want, actions, use_memory):
        if self.replacement_sku and (
            not self.replacement_url
            or not isinstance(self.replacement_sku, str)
            or len(self.replacement_sku) > 256
            or self.replacement_sku.strip() != self.replacement_sku
            or not self.replacement_sku.isprintable()
        ):
            raise ValueError("replacement_sku requires a replacement_url and an exact printable identifier")
        if self.request.max_pages > 20 or not 0 <= self.scrolls <= 12 or len(self.wait_for) > 512:
            raise ValueError("Use 1–20 pages, 0–12 scrolls and a wait_for of at most 512 characters")
        if self.fast_css and not (self.row and self.fields):
            raise ValueError("fast_css requires a row selector and fields")
        if len(allowed_read_posts or []) > 10:
            raise ValueError("Supply at most ten exact JSON search URLs")
        self.want_schema = parse_want_schema(want)
        if self.expected_gtin != "":
            from ..product_gtin import valid_gtin

            if not valid_gtin(self.expected_gtin):
                raise ValueError("Expected a valid GTIN of 8, 12, 13 or 14 digits including the check digit")
            if (
                self.request.max_pages != 1
                or self.row
                or self.row_path is not None
                or self.fields
                or self.field_paths
                or self.tableau
                or not self.want_schema
            ):
                raise ValueError(
                    "GTIN checks require one product page with want and automatic field selection"
                )
        self._check_projection()
        self.validated_actions = _validate_actions(actions)
        self._check_review()
        self._check_browser(allowed_read_posts)
        if self.row_path is not None and (self.row or self.fields or len(self.row_path) > 1024):
            raise ValueError("Use a JSON Pointer or CSS fields, separately")
        self.selection = selectors(self.row, self.fields or {}, next_selector)
        if self.tableau is not None and (
            not is_view(self.request.url)
            or self.row
            or self.fields
            or self.row_path is not None
            or self.request.browser == "off"
            or self.tableau.mode != "summary"
        ):
            raise ValueError("Use tableau with a published /views/ URL, summary mode and automatic rendering")
        # An endpoint selected after a custom action or in a profile may return a different dataset.
        self.remember_api = (
            use_memory
            and not self.expected_gtin
            and not self.replacement_url
            and not self.request.access_profile
            and not (
                self.row
                or self.fields
                or next_selector
                or self.htmx
                or self.validated_actions
                or self.allowed_posts
            )
            and not (self.wait_for or self.scrolls)
            and self.tableau is None
            and self.row_path is None
        )

    def _check_projection(self) -> None:
        if self.field_paths is not None and (
            not isinstance(self.field_paths, dict)
            or any(
                name not in self.want_schema
                or not isinstance(path, str)
                or not path.startswith("/")
                or len(path) > 1024
                or re.search(r"~(?![01])", path)
                for name, path in self.field_paths.items()
            )
        ):
            raise ValueError("field_paths must map requested want names to exact row JSON Pointers")
        if self.strict and not (self.want_schema or self.fields or self.required_fields):
            raise ValueError("strict requires want, fields or required_fields to define the expected record")

    def _check_review(self) -> None:
        if self.expected_total is not None and (
            type(self.expected_total) is not int or self.expected_total < 0
        ):
            raise ValueError("expected_total must be a nonnegative integer")
        if self.required_fields is not None and (
            not isinstance(self.required_fields, list)
            or len(self.required_fields) > 40
            or any(not isinstance(f, str) or not f.strip() or len(f) > 256 for f in self.required_fields)
        ):
            raise ValueError(
                "Use up to 40 nonempty required fields or JSON Pointers, each at most 256 characters"
            )
        if len(self.key_field) > 256 or (self.key_field and not self.key_field.strip()):
            raise ValueError("Use a nonempty key_field of at most 256 characters")
        if self.nullable_fields is not None and (
            not isinstance(self.nullable_fields, list)
            or len(self.nullable_fields) > 40
            or any(
                not isinstance(f, str)
                or f not in (self.want_schema or self.fields or {})
                or f in (self.required_fields or [])
                or f == self.key_field
                for f in self.nullable_fields
            )
            or (self.nullable_fields and not self.strict)
        ):
            raise ValueError(
                "nullable_fields must name strict output fields outside required_fields and key_field"
            )
        if self.since_run:
            run_path(self.since_run)
            if not self.key_field:
                raise ValueError("key_field (1–256 chars) is required when since_run is set")

    def _check_browser(self, allowed_read_posts: list[str] | None) -> None:
        self.allowed_posts = set()
        for value in allowed_read_posts or []:
            if len(value) > 8000 or "*" in value or "#" in value or WRITE.search(value):
                raise ValueError("Expected exact read endpoints")
            self.allowed_posts.add(normalize_url(value))
        if self.force_render and self.request.browser == "off":
            raise ValueError("Forced rendering requires a browser")
        if self.revalidate and (self.request.browser != "off" or self.request.access_profile or self.htmx):
            raise ValueError("Revalidation requires render=off, a public request and no HTMX variant")
        if self.request.browser == "off" and (
            self.wait_for or self.scrolls or self.allowed_posts or self.validated_actions
        ):
            raise ValueError(
                "wait_for, scrolls, actions and declared search requests require browser rendering"
            )
