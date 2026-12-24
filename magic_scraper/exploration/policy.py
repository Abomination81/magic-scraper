"""Request validation, read-only POST classification and eligible UI actions."""

from __future__ import annotations

import json
import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_serializer, model_validator

from ..discovery import DOWNLOAD, WRITE
from ..event_spec import EventCaptureOptions
from ..models import DiscoveryRequest
from ..native_download_spec import NativeDownloadOptions
from ..sessions import PrepareSessionRequest
from ..urls import normalize_url
from ..visual_spec import VisualCaptureOptions

DANGER = re.compile(
    r"\b(delete|unsubscribe|purchase|checkout|buy now|pay|place order|send message|subscribe|sign up|register|log ?out|sign out|save|create|upload)\b",
    re.I,
)
READ_BUTTON = re.compile(
    r"\b(search|find|filter|apply|show|view|details|next|previous|prev|more|load|expand|open|menu|browse|reset|clear)\b",
    re.I,
)


class ExploreRequest(DiscoveryRequest):
    visual_capture: VisualCaptureOptions | None = None
    event_capture: EventCaptureOptions | None = None
    session_repair: PrepareSessionRequest | None = None
    max_session_repairs: int = Field(default=1, ge=0, le=3)
    max_session_repair_attempts: int = Field(default=3, ge=0, le=20)
    native_downloads: NativeDownloadOptions | None = None
    capture_browser_files: bool = False
    max_browser_files: int = Field(default=100, ge=1, le=100000)
    max_browser_file_bytes: int = Field(default=100 * 1024**2, ge=1, le=10 * 1024**4)
    max_browser_active_downloads: int = Field(default=4, ge=1, le=100)
    max_browser_download_seconds: float = Field(default=60, ge=0.1, le=3600)
    max_browser_event_wait_seconds: float = Field(default=0.5, ge=0.1, le=30)
    max_total_bytes: int = Field(default=30_000_000, ge=1024, le=10 * 1024**4)
    discover_popups: bool = False
    max_targets: int = Field(default=8, ge=1, le=100)
    max_target_wait_seconds: float = Field(default=2, ge=0.1, le=30)

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        if self.visual_capture is None:
            value.pop("visual_capture", None)
        if self.event_capture is None:
            value.pop("event_capture", None)
        if self.session_repair is None:
            for name in ("session_repair", "max_session_repairs", "max_session_repair_attempts"):
                value.pop(name, None)
        if self.native_downloads is None:
            value.pop("native_downloads", None)
        if not self.capture_browser_files:
            for name in (
                "capture_browser_files",
                "max_browser_files",
                "max_browser_file_bytes",
                "max_browser_active_downloads",
                "max_browser_download_seconds",
                "max_browser_event_wait_seconds",
            ):
                value.pop(name, None)
        if not self.discover_popups:
            value.pop("discover_popups", None)
            value.pop("max_targets", None)
            value.pop("max_target_wait_seconds", None)
        return value

    @model_validator(mode="after")
    def file_targets(self):
        if self.visual_capture is not None and self.browser == "obscura":
            raise ValueError(
                "Visual capture requires a browser with pixel rendering; choose auto or chromium"
            )
        if self.native_downloads is not None and not self.capture_browser_files:
            raise ValueError("native_downloads requires capture_browser_files")
        if self.capture_browser_files:
            self.discover_popups = True
        return self

    browser: Literal["auto", "obscura", "chromium"] = "auto"
    max_states: int = Field(default=30, ge=1, le=500)
    max_actions: int = Field(default=200, ge=0, le=5000)
    max_branches: int = Field(default=1000, ge=1, le=20000)
    max_action_depth: int = Field(default=6, ge=0, le=30)
    max_controls: int = Field(default=300, ge=1, le=2000)
    max_options: int = Field(default=30, ge=1, le=500)
    max_frames: int = Field(default=10, ge=1, le=100)
    max_scroll_steps: int = Field(default=8, ge=0, le=100)
    max_dom_items: int = Field(default=300, ge=1, le=2000)
    max_text_chars: int = Field(default=30000, ge=1000, le=500000)
    max_seconds: float = Field(default=120, ge=1, le=3600)
    settle_ms: int = Field(default=200, ge=50, le=2000)
    settle_timeout: float = Field(default=2, ge=0.2, le=20)
    form_values: dict[str, list[str]] = Field(default_factory=dict)
    click_selectors: list[str] = Field(default_factory=list, max_length=50)
    allowed_read_posts: list[str] = Field(default_factory=list, max_length=30)
    follow_links: bool = True
    static_discovery: bool = True
    max_branches_per_run: int = Field(default=1000, ge=1, le=20000)
    max_network_events: int = Field(default=100000, ge=1, le=1000000)
    max_checkpoint_bytes: int = Field(default=128 * 1024**2, ge=1024, le=2 * 1024**3)
    max_checkpoint_record_bytes: int = Field(default=20_000_000, ge=1024, le=100_000_000)
    max_validation_seconds: float = Field(default=60, ge=0.01, le=3600)
    retry_failed: bool = False

    @field_validator("allowed_read_posts")
    @classmethod
    def valid_posts(cls, values):
        return [normalize_url(v) for v in values]

    @field_validator("form_values")
    @classmethod
    def valid_values(cls, value):
        if len(value) > 30 or any(
            len(k) > 1000 or len(v) > 20 or any(len(x) > 2000 for x in v) for k, v in value.items()
        ):
            raise ValueError("Form values exceed selector/value limits")
        return value


class LimitReached(Exception):
    pass


def post_is_read(request, policy):
    if request.method != "POST":
        return False
    p = urlsplit(request.url)
    identity = f"{p.scheme}://{p.netloc}{p.path}"
    try:
        from ..arcgis_credentials import encoding_for, separate

        encoding = encoding_for(request.url, "POST", request.post_data, getattr(request, "headers", {}))
        if encoding == "form":
            from ..recipes import validate_body

            url, body, _, _ = separate(request.url, "POST", request.post_data, "form")
            return validate_body(url, body, False, "form") == "arcgis"
        body = json.loads(request.post_data or "")
        if not isinstance(body, dict):
            return False
        from ..graphql_ops import request_kind

        request_kind(
            request.url,
            body,
            allow_read_post=identity in policy.allowed_read_posts or request.url in policy.allowed_read_posts,
        )
        return True
    except (ValueError, TypeError):
        return False


def control_choices(explorer, control, path):
    reason = ""
    choices = []
    if not control["visible"]:
        reason = "hidden_control"
    elif control["disabled"]:
        reason = "disabled_control"
    elif control["sensitive"]:
        reason = "sensitive_or_file_control"
    elif DANGER.search(control["name"]):
        reason = "non_acquisition_action"
    else:
        if control["tag"] == "select":
            for option in control["options"]:
                if control["multiple"] and control["omitted_options"]:
                    reason = "multiselect_options_incomplete"
                    break
                if option["value_truncated"]:
                    reason = "option_value_limit"
                    continue
                if option["disabled"] or not option["value"]:
                    continue
                if control["multiple"]:
                    values = list(control["selected_values"])
                    values = (
                        [v for v in values if v != option["value"]]
                        if option["selected"]
                        else values + [option["value"]]
                    )
                elif option["selected"]:
                    continue
                else:
                    values = [option["value"]]
                choices.append(("select", values))
        elif control["type"] in ("checkbox", "radio"):
            if control["type"] != "radio" or not control["checked"]:
                choices.append(("check", not control["checked"]))
        elif control["tag"] in ("input", "textarea") and control["type"] not in ("submit", "button", "reset"):
            for selector in control["form_value_selectors"]:
                for value in explorer.request.form_values[selector]:
                    choices.append(("fill", value))
            if not choices:
                reason = "input_values_not_supplied"
        elif control["tag"] == "a" and control["href"]:
            if (
                control["download"] or DOWNLOAD.search(control["href"])
            ) and not explorer.request.capture_browser_files:
                reason = "download_link_recorded"
            elif (
                not explorer.request.follow_links
                or not (
                    explorer.discovery.transport.in_scope(control["href"])
                    or explorer.request.capture_browser_files
                    and control["href"].startswith(("blob:", "data:"))
                )
                or WRITE.search(control["href"])
            ):
                reason = "link_outside_exploration_policy"
            else:
                choices.append(
                    (
                        "navigate"
                        if control["target"] == "_blank" and not explorer.request.discover_popups
                        else "click",
                        control["href"]
                        if control["target"] == "_blank" and not explorer.request.discover_popups
                        else None,
                    )
                )
        elif control["tag"] == "summary":
            if not control["open"]:
                choices.append(("click", None))
        elif control["role"] == "tab":
            if control["selected"] != "true":
                choices.append(("click", None))
        elif (
            control["expanded"] == "false"
            or control["has_popup"]
            or control["role"] in ("menuitem", "option", "combobox")
            or READ_BUTTON.search(control["name"])
            or explorer.request.capture_browser_files
            and re.search(r"\b(download|export)\b", control["name"], re.I)
            or control["explicit_click"]
        ):
            form = control["form"]
            if control["type"] == "submit" and form and (form["sensitive"] or not form["valid"]):
                reason = "form_requires_valid_non_sensitive_inputs"
            elif (
                control["type"] == "submit"
                and form
                and form["method"] != "GET"
                and form["action"] not in explorer.request.allowed_read_posts
            ):
                reason = "form_post_not_enabled"
            else:
                choices.append(("click", None))
        elif control["tag"] in ("button", "input") or control["role"] == "button":
            reason = "unclassified_control"
        if control["hover_menu"] or control["has_popup"]:
            choices.append(("hover", None))
        if control["scroll"]:
            scroll = control["scroll"]
            count = sum(s["control_id"] == control["id"] and s["kind"] == "scroll" for s in path)
            if count >= explorer.request.max_scroll_steps:
                reason = "scroll_step_limit"
            else:
                if scroll["top"] + scroll["view_height"] < scroll["height"] - 2:
                    choices.append(
                        (
                            "scroll",
                            {"axis": "y", "amount": max(1, int(scroll["view_height"] * 0.8))},
                        )
                    )
                if scroll["left"] + scroll["view_width"] < scroll["width"] - 2:
                    choices.append(
                        (
                            "scroll",
                            {"axis": "x", "amount": max(1, int(scroll["view_width"] * 0.8))},
                        )
                    )
    return reason, choices
