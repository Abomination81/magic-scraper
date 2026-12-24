"""Native associated reads anchored to a verified ArcGIS collection and selected IDs."""

import hashlib
import hmac
import re
from typing import Literal
from urllib.parse import parse_qsl, urlsplit

from pydantic import Field, model_validator

from .arcgis_spec import is_layer, source_parameters
from .credentials import canonical, fingerprint, validate
from .hub_access import signing_key
from .models import Model
from .native_access import NativeAccess
from .sessions import ProfileLease
from .urls import fetch_url, normalize_url


class ArcGISSourceRead(Model):
    url: str
    method: Literal["GET", "POST"]
    body: dict[str, str] | None = None
    body_encoding: Literal["json", "form"] = "json"
    profile_identity: str = Field(min_length=1, max_length=200)
    source_binding: str = Field(pattern=r"^[a-f0-9]{64}$")
    core_contract: str = Field(pattern=r"^[a-f0-9]{64}$")
    layer: str
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    inventory_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def source_request(self):
        from .arcgis_credentials import separate

        if normalize_url(self.url) != self.url or not is_layer(self.url):
            raise ValueError("Native source must be an exact ArcGIS layer read")
        layer = re.sub(r"/query/?$", "", self.url.split("?", 1)[0], flags=re.I).rstrip("/")
        if self.layer != layer or (self.method == "POST") != (self.body_encoding == "form"):
            raise ValueError("Native source layer/method/encoding differs")
        if (self.body is not None) != (self.method == "POST"):
            raise ValueError("Native source body differs from its method")
        if separate(self.url, self.method, self.body, self.body_encoding)[2]:
            raise ValueError("Native source descriptors cannot contain credential parameters")
        return self

    def verify(self, profile):
        if not profile or profile.data["id"] != self.profile_identity:
            raise ValueError("Associated read profile differs from its source collection")
        native = NativeAccess(
            profile,
            self.source_binding,
            self.url,
            self.method,
            self.body,
            source_encoding="form" if self.body_encoding == "form" else None,
            adapter="arcgis",
            resource=self.layer,
            endpoints=[(self.method, self.layer), (self.method, self.layer + "/query")],
        )
        if native.contract != self.core_contract:
            raise ValueError("Associated read differs from the collected source credential contract")
        return native


def collected_source(source, options):
    """Call after DatasetSource and source ID validation, without retaining its profile lease."""
    core = source.meta("native_access_contract")
    if not core:
        return None  # Public/legacy collections retain their existing delivery semantics.
    if not options.access_profile:
        raise ValueError("Native associated reads require the source access profile")
    state, spec = source.meta("state"), source.meta("arcgis")
    plan = state["plan"]
    source_parameters(source)  # Verifies any saved original form against its template/recipe.
    body = spec.get("form_parameters") if plan.get("body_encoding") == "form" else None
    profile = ProfileLease(options.access_profile, options.profiles_dir, allow_expired=True)
    try:
        result = ArcGISSourceRead(
            url=plan["url"],
            method=plan.get("method", "GET"),
            body=body,
            body_encoding=plan.get("body_encoding", "json"),
            profile_identity=state["access_identity"],
            source_binding=plan.get("access_binding")
            or profile.operation_key(plan["url"], plan.get("method", "GET"), body, plan.get("body_encoding")),
            core_contract=core,
            layer=source.report["adapter"]["layer_url"],
            source_sha256=source.snapshot()["sha256"],
            inventory_sha256=spec["initial_id_hash"],
        )
        result.verify(profile)
        return result
    finally:
        profile.close()


class ArcGISAssociatedAccess(NativeAccess):
    def __init__(self, profile, source, kind, token_transport="header"):
        source.verify(profile)
        super().__init__(
            profile,
            source.source_binding,
            source.url,
            source.method,
            source.body,
            source_encoding="form" if source.body_encoding == "form" else None,
            adapter="arcgis_" + kind,
            resource=source.layer,
            endpoints=[("GET", source.layer)],
        )
        if token_transport not in ("header", "query"):
            raise ValueError("Unsupported ArcGIS associated token transport")
        self.source, self.kind, self.token_transport = source, kind, token_transport
        self.layers = {source.layer}
        self.relations = {}
        self.contract = fingerprint([1, source.model_dump(), kind, token_transport])

    def material(self, profile):
        entry = profile.data.get("access_bindings", {}).get(self.binding)
        validate(profile, self.binding, entry)
        values = entry.get("parameters", [])
        if len(values) > 1:
            raise ValueError("Associated reads require one unambiguous ArcGIS token parameter")
        return values

    def headers(self, profile, url, jar, method="GET", body=None, body_encoding=None):
        headers = super().headers(profile, url, jar, method, body, body_encoding)
        if self.phase(url, method, body, body_encoding) and self.token_transport == "header":
            values = self.material(profile)
            if values and values[0]["value"]:
                value = "Bearer " + values[0]["value"]
                old = headers.get("x-esri-authorization")
                if old and old != value:
                    raise ValueError("Conflicting ArcGIS header and parameter credentials")
                headers["x-esri-authorization"] = value
        return headers

    def parameters(self, profile, url, method="GET", body=None, body_encoding=None):
        if not self.phase(url, method, body, body_encoding) or self.token_transport == "header":
            return []
        return [{**p, "location": "query"} for p in self.material(profile)]

    def exact(self, url, phase):
        endpoint = url.split("?", 1)[0]
        service = self.source.layer.rsplit("/", 1)[0] + "/"
        if not endpoint.startswith(service) or not re.fullmatch(
            r"\d+(?:/queryRelatedRecords|/queryAttachments|/-?\d+/attachments(?:/\d+)?)?",
            endpoint[len(service) :],
        ):
            raise ValueError("Associated request is outside the selected ArcGIS service")
        self.endpoints.add(("GET", endpoint))
        return self.register(url, phase=phase)

    def metadata(self, layer):
        if layer not in self.layers:
            raise ValueError("Related layer was not advertised within the source service")
        return self.exact(layer + "?f=json", "metadata")

    def advertise(self, layer, spec):
        if layer not in self.layers:
            raise ValueError("Relationship metadata is outside the selected service graph")
        for relation in spec["relations"]:
            target = layer.rsplit("/", 1)[0] + "/" + str(relation["relatedTableId"])
            self.relations[layer, relation["id"]] = target
            self.layers.add(target)

    def related(self, url, member):
        parts = urlsplit(url)
        layer = url.split("/queryRelatedRecords?", 1)[0]
        params = dict(parse_qsl(parts.query))
        oid, rid = int(params["objectIds"]), int(params["relationshipId"])
        if (layer, rid) not in self.relations or not member(layer, oid):
            raise ValueError("Related read has an unselected node or unadvertised relationship")
        return self.exact(
            url, "related_count" if params.get("returnCountOnly") == "true" else "related_records"
        )

    def attachment_list(self, oid, member, *, layer=None):
        layer = layer or self.source.layer
        if layer not in self.layers:
            raise ValueError("Attachment layer is outside the validated source graph")
        if not member(oid):
            raise ValueError("Attachment read uses an unselected source feature")
        return self.exact(f"{layer}/{oid}/attachments?f=json", "attachment_inventory")

    def attachment_query(self, url, parents, member):
        layer = url.split("/queryAttachments?", 1)[0]
        params = dict(parse_qsl(urlsplit(url).query))
        if (
            layer not in self.layers
            or not 1 <= len(parents) <= 200
            or any(not member(oid) for oid in parents)
            or params.get("objectIds") != ",".join(map(str, parents))
            or set(params)
            - {"f", "objectIds", "returnUrl", "returnCountOnly", "resultOffset", "resultRecordCount"}
            or params.get("returnUrl") != "false"
        ):
            raise ValueError("Bulk attachment query is outside its selected source membership")
        return self.exact(
            url, "attachment_count" if params.get("returnCountOnly") == "true" else "attachment_page"
        )


class ArcGISAttachmentRead(Model):
    kind: Literal["arcgis_attachment_v1"] = "arcgis_attachment_v1"
    source: ArcGISSourceRead
    object_id: int = Field(strict=True, ge=-(2**63), le=2**63 - 1)
    attachment_id: int = Field(strict=True, ge=0, le=2**63 - 1)
    expected_size: int = Field(strict=True, ge=0, le=10 * 1024**4)
    name: str = Field(default="", max_length=2000)
    content_type: str = Field(default="", max_length=300)
    expected_sha256: Literal[""] = ""  # No source hash is invented from attachment metadata.
    token_transport: Literal["header", "query"] = "header"
    seal: str = Field(default="", pattern=r"^(?:[a-f0-9]{64})?$")

    def file_url(self):
        return f"{self.source.layer}/{self.object_id}/attachments/{self.attachment_id}"

    def signed_value(self):
        return self.model_dump(exclude={"seal"})

    def verify(self, profile, url, expected_sha256):
        self.source.verify(profile)
        expected = hmac.new(
            signing_key(profile), canonical(self.signed_value()).encode(), hashlib.sha256
        ).hexdigest()
        if not self.seal or not hmac.compare_digest(self.seal, expected):
            raise ValueError("Native attachment descriptor integrity verification failed")
        if fetch_url(normalize_url(url)) != self.file_url() or expected_sha256:
            raise ValueError("Attachment download differs from its native descriptor")
        native = ArcGISAssociatedAccess(profile, self.source, "attachment_file", self.token_transport)
        native.exact(url, "attachment_file")
        return native

    def register_cache_redirect(self, native, url):
        raise ValueError("ArcGIS attachment redirects require a separate observed delivery contract")


class GraphAttachmentScope(Model):
    root_layer: str
    layer: str
    graph_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    graph_checkpoint: str = Field(pattern=r"^[a-f0-9]{64}$")
    edges_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    layers_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    selected_ids_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def same_service(self):
        for url in (self.root_layer, self.layer):
            if (
                normalize_url(url) != url
                or urlsplit(url).query
                or not re.search(r"/FeatureServer/\d+$", url, re.I)
            ):
                raise ValueError("Graph attachment scope requires exact FeatureServer layers")
        if self.root_layer.rsplit("/", 1)[0] != self.layer.rsplit("/", 1)[0]:
            raise ValueError("Graph attachment scope cannot leave its original service")
        return self


class ArcGISGraphAttachmentRead(ArcGISAttachmentRead):
    kind: Literal["arcgis_graph_attachment_v1"] = "arcgis_graph_attachment_v1"
    graph: GraphAttachmentScope

    @model_validator(mode="after")
    def graph_source(self):
        if self.graph.root_layer != self.source.layer:
            raise ValueError("Graph attachment authority differs from its root source")
        return self

    def file_url(self):
        return f"{self.graph.layer}/{self.object_id}/attachments/{self.attachment_id}"


def issue_attachment(profile, source, oid, info, token_transport, *, graph=None):
    source.verify(profile)
    cls = ArcGISGraphAttachmentRead if graph else ArcGISAttachmentRead
    grant = cls(
        source=source,
        object_id=oid,
        attachment_id=info["id"],
        expected_size=info["size"],
        name=info.get("name", ""),
        content_type=info.get("contentType", ""),
        token_transport=token_transport,
        **({"graph": graph} if graph else {}),
    )
    grant.seal = hmac.new(
        signing_key(profile, create=True), canonical(grant.signed_value()).encode(), hashlib.sha256
    ).hexdigest()
    return grant
