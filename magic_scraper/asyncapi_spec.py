"""Protocol-neutral AsyncAPI declarations, never executed as collection requests."""

import base64
import json
import re

from .api_documents import DocumentError, MAX_BYTES, is_asyncapi, read
from .api_snapshot import ContractSnapshot, sha
from .asyncapi_refs import Resolver, fragment, pointer
from .urls import safe_url


class ContractParser(Resolver):
    def __init__(self, document, max_operations, max_entities=2000):
        super().__init__(document)
        self.v2 = document["asyncapi"].startswith("2.")
        self.max_operations = max_operations
        self.max_entities = max_entities
        self.entity_bytes = 0
        self.entities, self.relations = {}, []
        self.channels, self.servers, self.messages = {}, {}, {}
        self.entities_omitted = self.operations_omitted = self.operation_count = 0

    def add(self, kind, at, definition, **details):
        row = {"kind": kind, "pointer": at, "definition_pointer": definition, "state": "declared", **details}
        size = len(json.dumps(row, ensure_ascii=False).encode())
        if at not in self.entities and (
            len(self.entities) >= self.max_entities or self.entity_bytes + size > 4_000_000
        ):
            self.entities_omitted += 1
            self.issue(at, "entity_limit")
            return None
        self.entity_bytes += size
        self.entities[at] = row
        return at

    def link(self, source, target, relation):
        if source and target and source in self.entities and target in self.entities:
            item = {"source": source, "target": target, "relation": relation}
            if item not in self.relations:
                if len(self.relations) < 8000:
                    self.relations.append(item)
                else:
                    self.issue(source, "relation_limit")

    def object(self, value, at):
        value, target = self.resolve(value, at)
        if not isinstance(value, dict):
            self.issue(at, "expected_object")
            return None, target
        return value, target

    def metadata(self, row, at, *, traits=True):
        result = {}
        for name in ("title", "summary", "name", "contentType", "operationId"):
            if isinstance(row.get(name), str):
                result[name] = row[name][:300]
        if "parameters" in row:
            parameters = []
            for name, value in self.mapping(row["parameters"], pointer(at, "parameters")):
                obj, target = self.object(value, pointer(pointer(at, "parameters"), name))
                if obj is not None:
                    parameters.append({"name": name, "pointer": target, "address_variable": True})
                if len(parameters) >= 128:
                    self.issue(at, "parameter_summary_limit")
                    break
            result["parameters"] = parameters
        if "bindings" in row:
            bindings, target = self.object(row["bindings"], pointer(at, "bindings"))
            result["bindings"] = []
            for protocol, value in self.mapping(bindings or {}, target):
                binding, source = self.object(value, pointer(target, protocol))
                if binding is None:
                    continue
                info = {"protocol": protocol, "pointer": source}
                for key in ("method", "type", "bindingVersion"):
                    if isinstance(binding.get(key), str):
                        info[key] = binding[key][:100]
                for name in ("query", "headers"):
                    if name in binding:
                        info[name + "_schema"] = self.schema(binding[name], pointer(source, name))
                result["bindings"].append(info)
                if len(result["bindings"]) >= 32:
                    self.issue(at, "binding_summary_limit")
                    break
        if "security" in row:
            result["security"] = []
            values = row["security"]
            if not isinstance(values, list):
                self.issue(at, "invalid_security_list")
                values = []
            for index, value in enumerate(values[:100]):
                obj, target = self.object(value, pointer(pointer(at, "security"), index))
                if obj is not None:
                    result["security"].append(
                        {"pointer": target, "scheme_names": list(obj)[:100]}
                        if self.v2
                        else {
                            "pointer": target,
                            **{
                                key: obj[key]
                                for key in ("type", "scheme", "name", "in")
                                if isinstance(obj.get(key), str)
                            },
                        }
                    )
            if len(values) > 100:
                self.issue(at, "security_summary_limit")
        if traits and "traits" in row:
            result["traits"] = []
            values = row["traits"]
            if not isinstance(values, list):
                self.issue(at, "invalid_traits")
                values = []
            for index, value in enumerate(values[:32]):
                obj, target = self.object(value, pointer(pointer(at, "traits"), index))
                if obj is not None:
                    info = {"pointer": target, "metadata": self.metadata(obj, target, traits=False)}
                    if "headers" in obj:
                        info["headers_schema"] = self.schema(obj["headers"], pointer(target, "headers"))
                    result["traits"].append(info)
            self.issue(at, "trait_definitions_retained_without_flattening")
        return result

    def message(self, value, at, *, definition_at=None, role="channel", depth=0):
        if depth > 16 or len(self.entities) >= self.max_entities:
            self.entities_omitted += 1
            self.issue(at, "message_summary_limit")
            return None
        obj, target = self.object(value, definition_at or at)
        if obj is None:
            return self.add("message", at, target, role=role, unresolved=True)
        details = self.metadata(obj, target)
        if "contentType" not in details and isinstance(self.document.get("defaultContentType"), str):
            details["contentType"] = self.document["defaultContentType"][:300]
        details.update(role=role, unresolved=False)
        if "correlationId" in obj:
            correlation, source = self.object(obj["correlationId"], pointer(target, "correlationId"))
            if correlation is not None:
                details["correlation"] = {
                    "pointer": source,
                    "location": str(correlation.get("location", ""))[:1000],
                }
        for name in ("payload", "headers"):
            if name in obj:
                details[name + "_schema"] = self.schema(
                    obj[name], pointer(target, name), obj.get("schemaFormat", "")
                )
        key = self.add("message", at, target, **details)
        if self.v2 and "oneOf" in obj:
            variants = obj["oneOf"]
            if not isinstance(variants, list):
                self.issue(target, "invalid_message_alternatives")
            else:
                for index, child in enumerate(variants[:128]):
                    part = pointer(pointer(at, "oneOf"), index)
                    child_key = self.message(
                        child,
                        part,
                        definition_at=pointer(pointer(target, "oneOf"), index),
                        role="alternative",
                        depth=depth + 1,
                    )
                    self.link(key, child_key, "alternative_message")
                if len(variants) > 128:
                    self.issue(target, "message_alternative_limit")
        return key

    def channel(self, name, value, at):
        obj, target = self.object(value, at)
        if obj is None:
            return
        address = name if self.v2 else obj.get("address")
        if address is not None and not isinstance(address, str):
            self.issue(target, "invalid_channel_address")
            address = None
        key = self.add(
            "channel",
            at,
            target,
            channel_id=name,
            address=address,
            address_unknown=address is None,
            **self.metadata(obj, target),
        )
        if not key:
            return
        self.channels[at] = key
        self.messages[at] = {}
        if not self.v2:
            for message_name, message in self.mapping(obj.get("messages", {}), pointer(target, "messages")):
                if self.full():
                    break
                msg_at = pointer(pointer(at, "messages"), message_name)
                msg = self.message(
                    message, msg_at, definition_at=pointer(pointer(target, "messages"), message_name)
                )
                if msg:
                    self.messages[at][msg_at] = msg
                    self.link(key, msg, "declares_message")
        values = obj.get("servers")
        selected = list(self.servers) if values in (None, []) else []
        if values not in (None, []) and not isinstance(values, list):
            self.issue(target, "invalid_channel_servers")
        elif isinstance(values, list):
            for index, value in enumerate(values[:128]):
                if self.v2 and isinstance(value, str):
                    server = pointer("/servers", value)
                else:
                    server = self.selected_reference(
                        value, self.servers, pointer(pointer(target, "servers"), index)
                    )
                if server in self.servers:
                    selected.append(server)
                else:
                    self.issue(target, "unknown_channel_server")
            if len(values) > 128:
                self.issue(target, "server_selection_limit")
        for server in dict.fromkeys(selected):
            self.link(key, self.servers[server], "available_on_server")
        if self.v2:
            for action in ("subscribe", "publish"):
                if action in obj:
                    self.operation(
                        obj[action],
                        pointer(at, action),
                        definition_at=pointer(target, action),
                        action=action,
                        channel=at,
                    )

    def selected_reference(self, value, available, at):
        if not isinstance(value, dict) or "$ref" not in value:
            self.issue(at, "expected_selection_reference")
            return None
        _, _ = self.resolve(value, at)
        try:
            target, _ = fragment(value["$ref"])
        except (ValueError, UnicodeError):
            return None
        if target not in available:
            self.issue(at, "reference_outside_selected_definitions", value["$ref"])
            return None
        return target

    def select_messages(self, row, channel, at):
        available = self.messages.get(channel, {})
        if "messages" not in row:
            return list(available)
        if not isinstance(row["messages"], list):
            self.issue(at, "invalid_message_selection")
            return []
        result = []
        for index, value in enumerate(row["messages"][:1000]):
            target = self.selected_reference(value, available, pointer(pointer(at, "messages"), index))
            if target and target not in result:
                result.append(target)
        if len(row["messages"]) > 1000:
            self.issue(at, "message_selection_limit")
        return result

    def operation(self, value, at, *, definition_at=None, action=None, channel=None):
        if self.operation_count >= self.max_operations:
            self.operations_omitted += 1
            self.issue(at, "operation_limit")
            return
        obj, target = self.object(value, definition_at or at)
        if obj is None:
            return
        action = action if self.v2 else obj.get("action")
        if action not in ("publish", "subscribe") if self.v2 else action not in ("send", "receive"):
            self.issue(target, "invalid_operation_direction")
            return
        direction = {"publish": "receive", "subscribe": "send"}.get(action, action)
        if not self.v2:
            channel = self.selected_reference(obj.get("channel"), self.channels, pointer(target, "channel"))
        key = self.add(
            "operation",
            at,
            target,
            original_action=action,
            application_action=direction,
            channel=channel,
            unresolved=channel is None,
            **self.metadata(obj, target),
        )
        if not key:
            return
        self.operation_count += 1
        self.link(key, channel, "uses_channel")
        if self.v2:
            if "message" in obj:
                msg = self.message(
                    obj["message"],
                    pointer(at, "message"),
                    definition_at=pointer(target, "message"),
                    role="operation",
                )
                self.link(key, msg, "declares_message")
        else:
            self.entities[key]["message_selection"] = (
                "explicit" if "messages" in obj else "all_channel_messages"
            )
            for msg in self.select_messages(obj, channel, target):
                self.link(key, msg, "declares_message")
            if "reply" in obj:
                reply, source = self.object(obj["reply"], pointer(target, "reply"))
                if reply is not None:
                    reply_channel = (
                        self.selected_reference(
                            reply.get("channel"), self.channels, pointer(source, "channel")
                        )
                        if "channel" in reply
                        else None
                    )
                    reply_details = {
                        "channel": reply_channel,
                        "message_selection": "explicit" if "messages" in reply else "all_channel_messages",
                    }
                    if "address" in reply:
                        address, address_at = self.object(reply["address"], pointer(source, "address"))
                        if address is not None:
                            reply_details["address"] = {
                                "pointer": address_at,
                                "location": str(address.get("location", ""))[:1000],
                            }
                    reply_key = self.add("reply", pointer(at, "reply"), source, **reply_details)
                    self.link(key, reply_key, "declares_reply")
                    self.link(reply_key, reply_channel, "replies_on_channel")
                    for msg in self.select_messages(reply, reply_channel, source):
                        self.link(reply_key, msg, "declares_message")

    def full(self):
        if len(self.entities) >= self.max_entities or self.entity_bytes >= 4_000_000:
            self.entities_omitted += 1
            self.issue("", "entity_limit")
            return True
        return False

    def run(self):
        for name, value in self.mapping(self.document.get("servers", {}), "/servers"):
            if self.full():
                break
            at = pointer("/servers", name)
            obj, target = self.object(value, at)
            if obj is not None:
                details = {
                    key: obj[key][:8000]
                    for key in ("url", "host", "pathname", "protocol", "protocolVersion")
                    if isinstance(obj.get(key), str)
                }
                key = self.add("server", at, target, server_id=name, **details, **self.metadata(obj, target))
                if key:
                    self.servers[at] = key
        for name, value in self.mapping(self.document.get("channels", {}), "/channels"):
            if self.full():
                break
            self.channel(name, value, pointer("/channels", name))
        if not self.v2:
            for name, value in self.mapping(self.document.get("operations", {}), "/operations"):
                if self.full():
                    break
                self.operation(value, pointer("/operations", name))
        components = self.document.get("components", {})
        if not isinstance(components, dict):
            self.issue("/components", "expected_mapping")
            components = {}
        for name, value in self.mapping(components.get("messages", {}), "/components/messages"):
            if self.full():
                break
            self.message(value, pointer("/components/messages", name), role="definition")
        for name, value in self.mapping(components.get("schemas", {}), "/components/schemas"):
            if self.full():
                break
            at = pointer("/components/schemas", name)
            self.add("schema", at, at, schema=self.schema(value, at), role="definition")
        return self


def build(
    text,
    syntax,
    source_url,
    max_operations,
    *,
    response_sha256="",
    source_identity_sha256="",
    max_entities=2000,
):
    source_identity_sha256 = source_identity_sha256 or sha(source_url)
    text_hash = sha(text)
    identity = sha(
        json.dumps(
            [1, source_identity_sha256, text_hash, max_operations, max_entities], separators=(",", ":")
        )
    )
    retained = len(text.encode("utf-8")) <= MAX_BYTES
    base = dict(
        id=identity,
        source_url=safe_url(source_url),
        source_identity_sha256=source_identity_sha256,
        response_sha256=response_sha256,
        text_sha256=text_hash,
        source_base64=base64.b64encode(text.encode("utf-8")).decode("ascii") if retained else "",
        text_retained=retained,
        syntax=syntax,
        max_operations=max_operations,
        max_entities=max_entities,
        status="invalid",
    )
    try:
        document = read(text, syntax)
        if not is_asyncapi(document):
            raise DocumentError("Not an AsyncAPI declaration")
    except DocumentError as exc:
        return ContractSnapshot(**base, issues=[{"pointer": "", "reason": str(exc)}]).model_dump()
    version = str(document.get("asyncapi", ""))[:100]
    title = (
        str(document.get("info", {}).get("title", ""))[:300] if isinstance(document.get("info"), dict) else ""
    )
    if not re.fullmatch(r"(?:2\.6|3\.[01])\.[0-9]+", version):
        return ContractSnapshot(
            **{**base, "status": "unsupported"},
            version=version,
            title=title,
            issues=[{"pointer": "/asyncapi", "reason": "unsupported_asyncapi_version"}],
        ).model_dump()
    parser = ContractParser(document, max_operations, max_entities).run()
    return ContractSnapshot.from_parser(base, document, parser, version, title).model_dump()
