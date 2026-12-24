"""Concrete, sealed request observations separate from aggregate API operation shapes."""

from pydantic import Field, model_validator

from .batch_spec import digest
from .models import ApiOperation, Model
from .recipes import canonical, compile_operation, initial_body, initial_plan, resolved_body
from .request_templates import load_request, save_request
from .urls import clean, safe_url


class ApiCapture(Model):
    id: str = Field(pattern=r"^[a-f0-9]{64}$")
    request_ref: str = Field(pattern=r"^[a-f0-9]{64}$")
    operation: ApiOperation
    source_url: str = Field(max_length=8000)
    action: str = Field(max_length=2000)
    evidence_id: str = Field(max_length=100)
    response_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    profile_identity: str | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def sealed(self):
        if digest(canonical(self.model_dump(exclude={"id"}))) != self.id:
            raise ValueError("Captured request identity failed integrity verification")
        op = self.operation
        if (
            op.method != "POST"
            or op.request_ref != self.request_ref
            or op.status_code is None
            or not 200 <= op.status_code < 300
            or op.response_kind != "records"
            or not op.row_path
            or op.unresolved
        ):
            raise ValueError("Capture must describe a successful concrete POST record observation")
        return self


class CaptureCompileRequest(Model):
    capture: ApiCapture
    requests_dir: str | None = Field(default=None, max_length=4000)
    allow_read_post: bool = False


class CaptureImport(Model):
    path: str = Field(min_length=1, max_length=4000)
    requests_dir: str | None = Field(default=None, max_length=4000)
    read_post_refs: list[str] = Field(default_factory=list, max_length=2000)

    @model_validator(mode="after")
    def refs(self):
        import re

        if any(not re.fullmatch(r"[a-f0-9]{64}", r) for r in self.read_post_refs):
            raise ValueError("Read POST grants must be exact private request references")
        return self


def record_capture(discovery, op, source, action, evidence, response_hash, summary, *, access_binding=""):
    # Keep this response's shape, not the aggregate catalog's union/latest state.
    snapshot = ApiOperation(
        id=op.id,
        url=op.url,
        method="POST",
        request_ref=op.request_ref,
        operation_name=op.operation_name,
        state="observed",
        effect=op.effect,
        sources=[safe_url(source)],
        evidence_ids=[evidence],
        response_fields=summary["fields"],
        populated_fields=summary["populated_fields"],
        record_count_observed=summary["count"],
        row_path=summary["row_path"],
        response_kind="records",
        status_code=op.status_code,
        pagination_hints=summary["pagination"],
        request_shape={"access_binding": access_binding} if access_binding else {},
    )
    profile = discovery.transport.profile
    value = clean(
        dict(
            request_ref=op.request_ref,
            operation=snapshot.model_dump(),
            source_url=safe_url(source),
            action=action,
            evidence_id=evidence,
            response_sha256=response_hash,
            profile_identity=profile.data["id"] if profile else None,
        )
    )
    capture = ApiCapture(id=digest(canonical(value)), **value)
    if (
        capture.id not in discovery.captures
        and len(discovery.captures) >= discovery.request.max_operations * 20
    ):
        discovery.capture_incomplete = True
        discovery.defer(op.url, "capture_variant_limit")
        return
    discovery.captures[capture.id] = capture
    refs = op.request_shape.setdefault("captured_request_refs", [])
    if op.request_ref not in refs:
        refs.append(op.request_ref)
        refs.sort()


def compile_capture(request: CaptureCompileRequest):
    capture = request.capture
    template = load_request(capture.request_ref, request.requests_dir)
    if template["method"] != "POST" or safe_url(template["url"]) != capture.operation.url:
        raise ValueError("Captured private request endpoint differs from its observed operation")
    op = capture.operation.model_copy(update={"url": template["url"]})
    return compile_operation(op, allow_read_post=request.allow_read_post, requests_dir=request.requests_dir)


def canonical_collection(capture, requests_dir, owned_requests, *, allow_read_post=False):
    """Normalize only the pagination location positively selected by the compiler."""
    recipe = compile_capture(
        CaptureCompileRequest(
            capture=capture,
            requests_dir=str(requests_dir) if requests_dir else None,
            allow_read_post=allow_read_post,
        )
    )
    body = resolved_body(recipe, requests_dir)
    plan = initial_plan(recipe, body)
    body = initial_body(plan, body)
    ref = save_request(recipe.url, "POST", body, owned_requests, body_encoding=recipe.body_encoding)
    return recipe.model_copy(update={"request_ref": ref, "source_operation_id": ""})
