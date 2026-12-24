"""Choose unproven source fields using observed native identifiers."""

import re


def native_reference(field_id, source=""):
    match = re.fullmatch(r"\[(.+)\]\.\[([^\]]+)\]", field_id)
    if match:
        source, field_id = match.groups()
    match = re.fullmatch(r"(?:none|attr|avg|sum|min|max|count|cnt|usr):(.+):[^:]+", field_id)
    return source, match[1] if match else field_id


def field_candidates(paths, sources, selected):
    observed = {
        native_reference(field["id"], p["recipe"].get("source", ""))
        for p in paths
        if p["outcome"] == "observed"
        and p["recipe"].get("sheet") == selected["sheet"]
        and p["recipe"].get("worksheet") == selected["worksheet"]
        for field in p["fields"]
    }
    result = [
        (source["id"], field)
        for source in (sources or {}).get("items", [])
        for field in source["fields"]["items"]
        if native_reference(field["id"], source["id"]) not in observed
    ]
    return sorted(
        result,
        key=lambda item: (
            item[1].get("generated") is True,
            item[1].get("hidden") is True,
            item[1]["type"] != "string",
        ),
    )
