"""Bounded lexical values for static request discovery, without executing JavaScript."""

import ast
import json
import re

UNKNOWN = "{expression}"
FUNCTIONS = {
    "function_declaration",
    "function_expression",
    "arrow_function",
    "generator_function_declaration",
    "generator_function",
    "method_definition",
}
SCOPES = FUNCTIONS | {
    "program",
    "statement_block",
    "for_statement",
    "for_in_statement",
    "switch_body",
    "catch_clause",
    "with_statement",
}


class StaticValues:
    def __init__(self, data, root):
        self.data, self.scopes, self.bindings, self.parents, self.kinds = data, {}, {}, {}, {}
        self.tainted = set()
        nodes, stack = [], [(root, None)]
        while stack:
            node, scope = stack.pop()
            nodes.append(node)
            if node.type in {"function_declaration", "generator_function_declaration", "class_declaration"}:
                self.bind(scope, node.child_by_field_name("name"), None)
            if node.type in SCOPES:
                parent, scope = scope, node.id
                self.parents[scope], self.bindings[scope], self.kinds[scope] = parent, {}, node.type
                if node.type in FUNCTIONS | {"catch_clause"}:
                    self.bind(
                        scope,
                        node.child_by_field_name("parameters") or node.child_by_field_name("parameter"),
                        None,
                    )
                if node.type in {"function_expression", "generator_function"}:
                    self.bind(scope, node.child_by_field_name("name"), None)
                if node.type == "for_in_statement":
                    self.bind(scope, node.child_by_field_name("left"), None)
            self.scopes[node.id] = scope
            if node.type == "variable_declarator":
                owner = scope
                if node.parent.type == "variable_declaration":
                    while self.kinds[owner] not in FUNCTIONS | {"program"}:
                        owner = self.parents[owner]
                self.bind(owner, node.child_by_field_name("name"), node.child_by_field_name("value"))
            stack.extend((child, scope) for child in reversed(node.named_children))

        for node in nodes:
            if node.type in {"assignment_expression", "augmented_assignment_expression", "update_expression"}:
                self.taint(node.child_by_field_name("left") or node.child_by_field_name("argument"))
                self.taint_object(node.child_by_field_name("right"))
            elif node.type == "variable_declarator":
                value = node.child_by_field_name("value")
                if value is not None and value.type == "identifier":
                    binding = self.lookup(value)
                    if binding and binding[1] is not None and binding[1].type == "object":
                        self.tainted.add(binding[0].id)  # Mutable object aliases require runtime evidence.
            elif node.type == "call_expression":
                fn = node.child_by_field_name("function")
                if self.text(fn) in {"eval", "window.eval", "globalThis.eval"}:
                    scope = self.scopes[node.id]
                    while scope is not None:
                        for bindings in self.bindings[scope].values():
                            self.tainted.update(name.id for name, _ in bindings)
                        scope = self.parents[scope]
                if fn is not None and fn.type in {"member_expression", "subscript_expression"}:
                    self.taint_object(fn.child_by_field_name("object"))
                args = node.child_by_field_name("arguments")
                for index, arg in enumerate(args.named_children if args else []):
                    if self.text(fn) in {"fetch", "window.fetch", "globalThis.fetch"} and index == 1:
                        continue
                    if self.text(fn) == "JSON.stringify":
                        continue
                    self.taint_object(arg)
            elif node.type in {"return_statement", "yield_expression", "array"}:
                for child in node.named_children:
                    self.taint_object(child)
            elif node.type == "pair":
                self.taint_object(node.child_by_field_name("value"))
            elif (
                node.type == "unary_expression"
                and self.text(node.child_by_field_name("operator")) == "delete"
            ):
                self.taint(node.child_by_field_name("argument"))

    def text(self, node):
        return self.data[node.start_byte : node.end_byte].decode() if node is not None else ""

    def bind(self, scope, name, value):
        if name is None or scope is None:
            return
        if name.type in {"identifier", "shorthand_property_identifier_pattern"}:
            self.bindings[scope].setdefault(self.text(name), []).append((name, value))
            return
        # Destructuring and parameter defaults shadow outer names; their runtime
        # values are not inferred by this bounded evaluator.
        for child in name.named_children:
            self.bind(scope, child, None)

    def lookup(self, node):
        scope, name = self.scopes.get(node.id), self.text(node)
        while scope is not None:
            if self.kinds[scope] == "with_statement":
                return None
            if name in self.bindings[scope]:
                found = self.bindings[scope][name]
                return found[0] if len(found) == 1 else None
            scope = self.parents[scope]
        return None

    def root_identifier(self, node):
        while node is not None and node.type in {"member_expression", "subscript_expression"}:
            node = node.child_by_field_name("object")
        return node if node is not None and node.type == "identifier" else None

    def taint(self, node):
        name = self.root_identifier(node)
        if name is not None:
            binding = self.lookup(name)
            if binding:
                self.tainted.add(binding[0].id)

    def taint_object(self, node):
        if node is not None and node.type in {"member_expression", "subscript_expression"}:
            value = self.value(node)
            if not isinstance(value, dict) and value != UNKNOWN:
                return  # Passing a known scalar property does not expose its containing object.
        name = self.root_identifier(node)
        if name is not None:
            binding = self.lookup(name)
            if binding and binding[1] is not None and binding[1].type == "object":
                self.tainted.add(binding[0].id)

    def value(self, node, depth=0):
        if node is None or depth > 8:
            return UNKNOWN
        raw = self.text(node)
        if node.type == "string":
            try:
                return ast.literal_eval(raw)
            except (ValueError, SyntaxError):
                return raw[1:-1]
        if node.type == "template_string":
            return re.sub(r"\$\{[^}]*\}", UNKNOWN, raw[1:-1])
        if node.type == "identifier":
            binding = self.lookup(node)
            if (
                binding
                and binding[1] is not None
                and binding[0].id not in self.tainted
                and binding[0].start_byte < node.start_byte
            ):
                return self.value(binding[1], depth + 1)
            return UNKNOWN
        if node.type == "parenthesized_expression" and len(node.named_children) == 1:
            return self.value(node.named_children[0], depth + 1)
        if node.type == "binary_expression" and self.text(node.child_by_field_name("operator")) == "+":
            left = self.value(node.child_by_field_name("left"), depth + 1)
            right = self.value(node.child_by_field_name("right"), depth + 1)
            return str(left) + str(right) if isinstance(left, str) and isinstance(right, str) else UNKNOWN
        if node.type in {"member_expression", "subscript_expression"}:
            owner = self.value(node.child_by_field_name("object"), depth + 1)
            key = (
                self.text(node.child_by_field_name("property"))
                if node.type == "member_expression"
                else self.value(node.child_by_field_name("index"), depth + 1)
            )
            return owner.get(key, UNKNOWN) if isinstance(owner, dict) and isinstance(key, str) else UNKNOWN
        if node.type == "object":
            result = {}
            for child in node.named_children:
                if child.type != "pair":
                    return UNKNOWN  # Spreads/getters/methods can determine the request method.
                key_node = child.child_by_field_name("key")
                if key_node.type in {"property_identifier", "identifier"}:
                    key = self.text(key_node)
                elif key_node.type == "string":
                    key = self.value(key_node, depth + 1)
                else:
                    return UNKNOWN
                if key == "__proto__":
                    return UNKNOWN
                result[key] = self.value(child.child_by_field_name("value"), depth + 1)
            return result
        if node.type in {"number", "true", "false", "null"}:
            try:
                return json.loads(raw)
            except ValueError:
                pass
        return UNKNOWN
