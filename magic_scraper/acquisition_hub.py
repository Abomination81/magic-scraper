"""Native Hub jobs discovered by the shared frontier and their local extraction handoffs."""

from typing import Literal

from pydantic import Field, field_validator

from .hub import HubRequest
from .hub_access import revision_url
from .hub_urls import hub_origin, repository_link
from .models import Model
from .sessions import PrepareSessionRequest


class AcquisitionHubPolicy(Model):
    origins: list[str] = Field(
        default_factory=lambda: ["https://huggingface.co"], min_length=1, max_length=30
    )
    repo_types: list[Literal["dataset", "model", "space"]] = Field(
        default_factory=lambda: ["dataset", "model", "space"], min_length=1, max_length=3
    )
    include: list[str] = Field(default_factory=lambda: ["*"], min_length=1, max_length=100)
    exclude: list[str] = Field(default_factory=list, max_length=100)
    require_files: bool = True
    page_size: int = Field(default=1000, ge=1, le=1000)
    max_pages_per_run: int = Field(default=20, ge=1, le=100_000)
    max_tree_pages: int = Field(default=100_000, ge=1, le=1_000_000)
    max_entries: int = Field(default=2_000_000, ge=1, le=100_000_000)
    max_inventory_bytes: int = Field(default=1024**3, ge=1, le=100 * 1024**3)
    max_response_bytes: int = Field(default=2_000_000, ge=1024, le=20_000_000)
    session_repairs: list[PrepareSessionRequest] = Field(default_factory=list, max_length=30)
    max_session_repairs: int = Field(default=1, ge=0, le=3)

    @field_validator("origins")
    @classmethod
    def valid_origins(cls, values):
        return list(dict.fromkeys(hub_origin(v) for v in values))

    @field_validator("include", "exclude")
    @classmethod
    def patterns(cls, values):
        return HubRequest.valid_patterns(values)


def enqueue_hub(a, task):
    policy = a.request.hub
    if policy is None or not a.request.download_files or task["status"] != "hub":
        return False
    link = repository_link(task["item"]["url"], policy.origins)
    if link is None:
        raise ValueError("Native Hub handoff no longer matches its observed repository URL")
    source = {"resource": task["id"], "observed_url": task["item"]["url"], **link}
    if link["repo_type"] not in policy.repo_types:
        a.issue(task["id"], "repository_type_excluded_by_policy", source)
        return True
    spec = {k: link[k] for k in ("hub_url", "repo_type", "repo_id", "revision")}
    a.enqueue("hub", spec, source, "discovery")
    return True


def hub_request(a, job):
    from .credentials import request_context
    from .hub_repair import validate_repair

    policy = a.request.hub
    if policy is None:
        raise ValueError("Native Hub job requires its original acquisition policy")
    values = a.options(a.request.downloads)
    values.update(policy.model_dump(exclude={"origins", "repo_types", "session_repairs"}), **job["spec"])
    request = HubRequest.model_validate(values)
    expected = request_context(revision_url(request))
    matching = [
        r
        for r in policy.session_repairs
        if any(request_context(p.url, p.method, p.body(r.requests_dir)) == expected for p in r.probes)
    ]
    if len(matching) > 1:
        raise ValueError("Multiple session repairs match this Hub revision; select one workflow")
    if matching:
        request.session_repair = matching[0]
        validate_repair(request)
    return request
