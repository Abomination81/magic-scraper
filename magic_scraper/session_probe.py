"""Independent HTTP checks of a candidate browser session, before promotion."""

from typing import Literal
import asyncio

from pydantic import Field, model_validator, model_serializer

from .models import Model
from .credentials import binding_key, fingerprint, material_fingerprint, request_context
from .urls import normalize_url, safe_url
from .tableau_spec import TableauQuery, is_view
from .session_file_probe import FileProbe, verify_file_response


class SessionProbe(Model):
    url: str = Field(min_length=1, max_length=8000)
    method: Literal["GET", "POST"] = "GET"
    request_ref: str = Field(default="", pattern=r"^(?:[a-f0-9]{64})?$")
    allow_read_post: bool = False
    row_path: str = ""
    item_path: str = ""
    min_records: int = Field(default=1, ge=0, le=100_000)
    required_fields: list[str] = Field(default_factory=list, max_length=50)
    expected_values: dict[str, str | int | bool | None] = Field(default_factory=dict, max_length=30)
    response_kind: Literal["records", "object", "tableau", "file"] = "records"
    tableau: TableauQuery | None = None
    file: FileProbe | None = None
    expected_types: dict[
        str, Literal["string", "integer", "number", "boolean", "array", "object", "null"]
    ] = Field(default_factory=dict, max_length=30)

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        if self.response_kind == "records":
            value.pop("response_kind", None)
        if not self.expected_types:
            value.pop("expected_types", None)
        if self.tableau is None:
            value.pop("tableau", None)
        if self.file is None:
            value.pop("file", None)
        return value

    @model_validator(mode="after")
    def contract(self):
        from .recipes import CollectionRecipe

        self.url = normalize_url(self.url)
        CollectionRecipe(
            url=self.url,
            row_path=self.row_path,
            item_path=self.item_path,
            required_fields=[*self.required_fields, *self.expected_values, *self.expected_types],
        )
        if self.response_kind == "object":
            if self.item_path or self.min_records != 1:
                raise ValueError("Object probes cannot use record count or item extraction options")
            if not any([*self.required_fields, *self.expected_values, *self.expected_types]):
                raise ValueError("Object probes need a field, expected value or type contract")
        if self.response_kind == "tableau":
            if (
                self.method != "GET"
                or not is_view(self.url)
                or self.row_path
                or self.item_path
                or self.required_fields
                or self.expected_values
                or self.expected_types
            ):
                raise ValueError("Tableau probes require a GET view and a Tableau selection")
        elif self.tableau is not None:
            raise ValueError("Tableau selection requires a Tableau probe")
        if self.response_kind == "file":
            if (
                self.file is None
                or self.row_path
                or self.item_path
                or self.required_fields
                or self.expected_values
                or self.expected_types
                or self.min_records != 1
            ):
                raise ValueError("File probes require only a file response contract")
        elif self.file is not None:
            raise ValueError("File contract requires a file probe")
        if (self.method == "POST") != bool(self.request_ref):
            raise ValueError("POST probes require a private request reference; GET probes cannot use one")
        return self

    def body(self, directory):
        if self.method == "GET":
            return None
        from .request_templates import load_request
        from .recipes import validate_body

        value = load_request(self.request_ref, directory)
        if value["url"] != self.url or value["method"] != self.method:
            raise ValueError("Probe endpoint differs from private request template")
        validate_body(self.url, value["body"], self.allow_read_post, value.get("body_encoding", "json"))
        return value["body"]

    def encoding(self, directory):
        if self.method == "GET":
            return None
        from .request_templates import load_request

        return "form" if load_request(self.request_ref, directory).get("body_encoding") == "form" else None

    def check_response(self, data):
        from .recipes import MISSING, extract_rows, pointer

        if self.response_kind == "object":
            value = pointer(data, self.row_path)
            if not isinstance(value, dict):
                raise ValueError("Session probe object contract failed")
            rows, receipt = [value], {"response_kind": "object", "objects": 1}
        else:
            rows = extract_rows(self.model_dump(), data)
            if len(rows) < self.min_records:
                raise ValueError("Session probe record contract failed")
            receipt = {"records": len(rows)}
        if any(pointer(row, path) is MISSING for row in rows for path in self.required_fields):
            raise ValueError("Session probe required field missing")
        if any(
            type(pointer(data, path)) is not type(value) or pointer(data, path) != value
            for path, value in self.expected_values.items()
        ):
            raise ValueError("Session probe expected value did not match")
        types = {
            "string": (str,),
            "integer": (int,),
            "number": (int, float),
            "boolean": (bool,),
            "array": (list,),
            "object": (dict,),
            "null": (type(None),),
        }
        if any(type(pointer(data, path)) not in types[kind] for path, kind in self.expected_types.items()):
            raise ValueError("Session probe expected type did not match")
        return receipt


async def verify_probes(request, profile, discovery, requests_used, browser_bytes=0, *, deadline=None):
    from .access import AccessController
    from .harvest import Collector
    from .transport import Transport

    remaining = request.max_requests - requests_used - discovery.transport.requests
    if remaining < 1:
        raise ValueError("Session probe request budget exhausted")
    policy = request.model_copy(
        update={
            "max_requests": remaining,
            "max_total_bytes": max(0, request.max_total_bytes - browser_bytes - discovery.transport.bytes),
        }
    )
    delivery = Transport(policy, profile=profile)
    # Explicit probes can test a repaired credential; they cannot bypass an origin cooldown.
    access = AccessController(profile.data.get("access"))
    delivery.access.states = {
        host: {"retry_at": state.get("retry_at", 0), "native_retry_hold": state.get("native_retry_hold", "")}
        for host, state in access.states.items()
    }
    receipts = []
    loop = asyncio.get_running_loop()
    deadline = loop.time() + request.max_seconds if deadline is None else deadline

    def tick():
        if loop.time() >= deadline:
            raise ValueError("Session file probe time budget exhausted")

    try:
        for probe in request.probes:
            if not delivery.in_scope(probe.url) or not await discovery.robots_allowed(probe.url):
                raise ValueError("Session probe outside scope or disallowed by robots")
            delivery.policy = policy.model_copy(
                update={"max_requests": request.max_requests - requests_used - discovery.transport.requests}
            )
            if probe.response_kind == "tableau":
                from .tableau_probe import verify_tableau_probe

                verified = await verify_tableau_probe(probe, request, delivery)
                access.verify(probe.url, verified["access_binding"])
                receipts.append(
                    dict(
                        probe_id=fingerprint(probe.model_dump()),
                        url=safe_url(probe.url),
                        method=probe.method,
                        **verified,
                    )
                )
                continue
            body = probe.body(request.requests_dir)
            encoding = probe.encoding(request.requests_dir)
            sent_headers = delivery.credential_headers(probe.url, probe.method, body, body_encoding=encoding)
            observation = await delivery.request(
                probe.method,
                probe.url,
                json_body=body,
                body_encoding=encoding,
                read_only=True,
                retry_attempts=1,
                follow_redirects=False,
                retain_bytes=probe.response_kind == "file",
            )
            if (
                observation.state != "accessible"
                or not observation.status_code
                or not (200 <= observation.status_code < 300)
            ):
                raise ValueError("Session probe failed: " + observation.state)
            if probe.response_kind == "file":
                verified = verify_file_response(probe, observation, tick)
            else:
                data = Collector.decode(observation)
                verified = probe.check_response(data)
            context = request_context(probe.url, probe.method, body, encoding)
            key = binding_key(profile.data["id"], context)
            if key not in profile.data.get("access_bindings", {}):
                profile.observe_headers(probe.url, sent_headers, probe.method, body, body_encoding=encoding)
            access.verify(probe.url, key)
            receipts.append(
                dict(
                    probe_id=fingerprint(probe.model_dump()),
                    url=safe_url(probe.url),
                    method=probe.method,
                    access_binding=key,
                    **verified,
                    response_sha256=observation.content_hash,
                    engine="httpx",
                )
            )
    except BaseException as exc:
        exc.session_metrics = {"requests": delivery.requests, "response_bytes": delivery.bytes}
        raise
    finally:
        await delivery.close()
    profile.data["access"] = access.states
    profile.data["api_verification"] = {
        "material_hash": material_fingerprint(profile.data),
        "probes": receipts,
    }
    profile.dirty = True
    return {"requests": delivery.requests, "response_bytes": delivery.bytes, "probes": receipts}
