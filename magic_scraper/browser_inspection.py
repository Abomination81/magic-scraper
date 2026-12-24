"""Per-capture content eligibility, distinct from successful byte transfer."""

from collections import Counter
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator
from .models import Model

from .browser_content import inspect_body
from .recipes import canonical

DATA_SUFFIXES = (
    ".csv",
    ".tsv",
    ".tab",
    ".json",
    ".jsonl",
    ".ndjson",
    ".geojson",
    ".pdf",
    ".parquet",
    ".zip",
    ".gz",
    ".tgz",
    ".tar",
    ".xlsx",
    ".xls",
    ".xlsb",
    ".ods",
    ".jpg",
    ".jpeg",
    ".png",
)

STATES = {
    "accessible",
    "redirect",
    "unobserved",
    "challenge",
    "authentication_required",
    "forbidden",
    "rate_limited",
    "not_found",
    "network_error",
    "server_error",
    "http_error",
    "soft_404",
    "application_error",
}


class ResponseSummary(Model):
    mode: Literal["generated", "unobserved", "native", "browser", "mixed"]
    candidates: int = Field(ge=0, le=100000)
    observed: int = Field(ge=0, le=100000)
    incomplete: int = Field(ge=0, le=100000)
    classifications: dict[str, int]

    @model_validator(mode="after")
    def counts(self):
        if (
            set(self.classifications) - STATES
            or any(type(v) is not int or v < 1 for v in self.classifications.values())
            or sum(self.classifications.values()) != self.candidates
            or self.observed > self.candidates
            or self.incomplete > self.candidates
            or self.mode not in {"native", "browser", "mixed"}
            and self.candidates
        ):
            raise ValueError("Browser inspection response summary corrupt")
        return self


def validate_shape(value):
    if not isinstance(value, dict) or set(value) != {
        "version",
        "payload_sha256",
        "payload_bytes",
        "body",
        "response",
        "classification",
        "eligible",
    }:
        raise ValueError("Browser inspection shape corrupt")
    if (
        value["version"] not in {1, 2}
        or type(value["version"]) is not int
        or type(value["eligible"]) is not bool
    ):
        raise ValueError("Browser inspection version or eligibility corrupt")
    if value["classification"] not in STATES | {
        "no_access_signal",
        "content_mismatch",
        "response_uncertain",
        "response_failure",
        "inspection_limit",
    }:
        raise ValueError("Browser inspection classification corrupt")
    if value["eligible"] != (value["classification"] == "no_access_signal"):
        raise ValueError("Browser inspection eligibility disagrees with classification")
    ResponseSummary.model_validate(value["response"], strict=True)
    if (value["version"] == 2) != (value["response"]["mode"] in {"browser", "mixed"}):
        raise ValueError("Browser inspection response source version mismatch")
    body = value["body"]
    if not isinstance(body, dict) or set(body) != {
        "version",
        "representation",
        "classification",
        "reasons",
        "scanned_bytes",
        "scanned_sha256",
        "complete",
        "encoding",
    }:
        raise ValueError("Browser body inspection shape corrupt")
    if len(canonical(value).encode()) > 8192:
        raise ValueError("Browser inspection metadata bound exceeded")


class BrowserContentFailure(ValueError):
    def __init__(self, captures, reason):
        self.capture_ids = sorted(captures)
        super().__init__("browser_download:" + reason)


def response_summary(event=None, responses=None, *, scheme="http"):
    mode = "generated" if scheme in {"blob", "data"} else "unobserved"
    values = []
    if event is not None and mode != "generated":
        mode = "native"
        values = [(responses or {}).get(key, {}) for key in event.get("response_candidates", [])]
        sources = {v.get("source", "browser_fetch") for v in values}
        if "playwright_response" in sources:
            mode = "browser" if sources == {"playwright_response"} else "mixed"
        if event.get("ordinary_metadata_incomplete"):
            mode = "mixed" if "browser_fetch" in sources else "browser"
    return dict(
        mode=mode,
        candidates=len(values),
        observed=sum(v.get("response_state") == "observed" for v in values),
        incomplete=len(values)
        if event and event.get("ordinary_metadata_incomplete")
        else sum(bool(v.get("metadata_incomplete")) for v in values),
        classifications=dict(
            sorted(Counter(v.get("classification") or "unobserved" for v in values).items())
        ),
    )


def inspect_file(path, raw, summary=None, tick=lambda: None):
    body = inspect_body(Path(path), tick)
    summary = summary or response_summary(scheme=raw["scheme"])
    summary = ResponseSummary.model_validate(summary, strict=True).model_dump()
    state = body["classification"]
    bad = [kind for kind in summary["classifications"] if kind not in {"accessible", "redirect"}]
    if bad:
        state = next(
            (k for k in ["challenge", "authentication_required", "forbidden", "rate_limited"] if k in bad),
            "response_failure",
        )
    elif summary["mode"] in {"native", "browser", "mixed"} and (
        not summary["candidates"]
        or summary["incomplete"]
        or summary["observed"] != summary["candidates"]
        or summary["mode"] in {"browser", "mixed"}
        and summary["candidates"] != 1
    ):
        state = "response_uncertain"
    if (
        state == "no_access_signal"
        and body["representation"] == "html"
        and raw["name"].lower().endswith(DATA_SUFFIXES)
    ):
        state = "content_mismatch"
    return dict(
        version=2 if summary["mode"] in {"browser", "mixed"} else 1,
        payload_sha256=raw["sha256"],
        payload_bytes=raw["bytes"],
        body=body,
        response=summary,
        classification=state,
        eligible=state == "no_access_signal",
    )


def verify_inspection(path, raw, tick=lambda: None, summary=None):
    saved = raw.get("inspection")
    if saved is not None:
        if summary is not None and saved.get("response") != summary:
            raise ValueError("Browser inspection response evidence changed")
        expected = inspect_file(path, raw, saved.get("response"), tick)
        if canonical(expected) != canonical(saved):
            raise ValueError("Browser content inspection disagrees with original payload")
        return expected
    # Legacy captures have no content-validation claim. Screen their original bytes
    # without rewriting their sealed identity or manifest.
    return inspect_file(path, raw, summary, tick)
