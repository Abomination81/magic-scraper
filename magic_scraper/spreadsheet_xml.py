"""Bounded event-fed XML; DTDs/entities/external references never run."""

from collections import deque
from xml.parsers import expat
from .spreadsheet_spec import SpreadsheetProblem


def local(name):
    return name.rsplit("}", 1)[-1]


def namespace(name):
    return name.rsplit("}", 1)[0] if "}" in name else ""


def events(stream, limits, tick):
    parser = expat.ParserCreate(namespace_separator="}")
    queue, stack, fed = deque(), [], 0

    def reject(*_):
        raise SpreadsheetProblem("xml_dtd_or_entity_forbidden")

    def start(tag, attrs):
        stack.append(tag)
        if len(stack) > limits.max_xml_depth:
            raise SpreadsheetProblem("xml_depth_budget")
        if (
            len(tag.encode()) + sum(len(k.encode()) + len(v.encode()) for k, v in attrs.items())
            > limits.max_xml_token_bytes
        ):
            raise SpreadsheetProblem("xml_token_budget")
        queue.append(("start", tag, attrs))

    def text(value):
        queue.append(("text", value, None))

    def end(tag):
        queue.append(("end", tag, None))
        stack.pop()

    parser.StartElementHandler, parser.EndElementHandler, parser.CharacterDataHandler = start, end, text
    parser.StartDoctypeDeclHandler = parser.EntityDeclHandler = parser.ExternalEntityRefHandler = reject
    try:
        while True:
            tick()
            block = stream.read(min(16384, limits.max_xml_bytes - fed + 1))
            fed += len(block)
            if fed > limits.max_xml_bytes:
                raise SpreadsheetProblem("xml_byte_budget")
            parser.Parse(block, not block)
            # Incomplete attributes/tokens can otherwise accumulate inside Expat before an event.
            if fed - parser.CurrentByteIndex > limits.max_xml_token_bytes:
                raise SpreadsheetProblem("xml_token_budget")
            while queue:
                yield queue.popleft()
            if not block:
                break
    except expat.ExpatError as exc:
        raise SpreadsheetProblem("malformed_xml") from exc


class Tree:
    def __init__(self, maximum):
        self.maximum, self.size, self.stack = maximum, 0, []
        self.root = None

    def add(self, event, tag, attrs):
        self.size += (
            len(tag.encode())
            + (sum(len(k.encode()) + len(v.encode()) for k, v in attrs.items()) if attrs else 0)
            + 32
        )
        if self.size > self.maximum:
            raise SpreadsheetProblem("xml_element_budget")
        if event == "start":
            value = {"tag": tag, "attributes": attrs, "text": "", "children": []}
            if self.stack:
                self.stack[-1]["children"].append(value)
            else:
                self.root = value
            self.stack.append(value)
        elif event == "text":
            if self.stack:
                self.stack[-1]["text"] += tag
        else:
            self.stack.pop()


def document(stream, limits, tick):
    tree = Tree(limits.max_metadata_bytes)
    for event in events(stream, limits, tick):
        tree.add(*event)
    if tree.root is None:
        raise SpreadsheetProblem("empty_xml")
    return tree.root


def children(node, tag):
    return [
        c
        for c in node["children"]
        if local(c["tag"]) == tag and namespace(c["tag"]) == namespace(node["tag"])
    ]


def child(node, tag):
    return next(iter(children(node, tag)), None)


def rich_text(node):
    # Phonetic runs are metadata, not part of the primary cell string.
    result = []
    for c in node["children"]:
        if namespace(c["tag"]) != namespace(node["tag"]):
            continue
        if local(c["tag"]) == "t":
            result.append(c["text"])
        elif local(c["tag"]) == "r":
            result.extend(t["text"] for t in children(c, "t"))
    return "".join(result)
