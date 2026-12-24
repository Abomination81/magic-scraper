"""Socrata endpoint recognition and a deliberately bounded row-query contract."""

import re
from urllib.parse import urlencode, urlsplit

ID = r"[a-z0-9]{4}-[a-z0-9]{4}"
RESOURCE = re.compile(r"^/resource/(" + ID + r")\.json/?$", re.I)
V3 = re.compile(r"^/api/v3/views/(" + ID + r")/query\.json/?$", re.I)
META = re.compile(r"^/api/views/(" + ID + r")(?:\.json)?/?$", re.I)


def endpoint(url):
    path = urlsplit(url).path
    for kind, pattern in (("2.1", RESOURCE), ("3.0", V3), ("metadata", META)):
        match = pattern.fullmatch(path)
        if match:
            return kind, match[1].lower()
    return None


def top_words(text):
    """Find top-level clause tokens; never interpret quoted strings as clauses."""
    if not isinstance(text, str) or len(text) > 150_000:
        raise ValueError("socrata_query_too_large_or_invalid")
    words, depth, i = [], 0, 0
    while i < len(text):
        ch = text[i]
        if ch in "'\"`":
            quote = ch
            i += 1
            while i < len(text):
                if text[i] == quote:
                    if i + 1 < len(text) and text[i + 1] == quote:
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            else:
                raise ValueError("socrata_unterminated_query_quote")
            continue
        if ch == ";" or text[i : i + 2] in ("--", "/*", "*/", "|>"):
            raise ValueError("socrata_multi_stage_or_commented_query_unsupported")
        if ch == "(":
            depth += 1
            if depth > 100:
                raise ValueError("socrata_query_nesting_limit")
        elif ch == ")":
            depth -= 1
            if depth < 0:
                raise ValueError("socrata_unbalanced_query")
        elif depth == 0 and (ch.isalpha() or ch == "_"):
            end = i + 1
            while end < len(text) and (text[end].isalnum() or text[end] == "_"):
                end += 1
            words.append((text[i:end].lower(), i, end))
            i = end
            continue
        i += 1
    if depth:
        raise ValueError("socrata_unbalanced_query")
    return words


def projection(value):
    fields = [f.strip() for f in value.split(",")]
    if not fields or any(not re.fullmatch(r"\*|:\*|(?::)?[A-Za-z_][A-Za-z0-9_]*", f) for f in fields):
        raise ValueError("socrata_row_projection_requires_fields_not_aggregates_or_expressions")
    if len(fields) != len(set(fields)):
        raise ValueError("socrata_duplicate_projection_field")
    # Current SoQL requires star selections before explicit fields.
    return [f for f in fields if f in ("*", ":*")] + [f for f in fields if f not in ("*", ":*")]


def parse_query(query):
    words = top_words(query)
    if not words or words[0][0] != "select" or query[: words[0][1]].strip():
        raise ValueError("socrata_read_select_query_required")
    clauses = [("select", words[0][1], words[0][2])]
    for index, (word, start, end) in enumerate(words[1:], 1):
        if word in ("from", "join", "union", "intersect", "except", "group", "having", "search", "distinct"):
            raise ValueError("socrata_join_aggregate_or_search_query_requires_separate_contract")
        if word in ("where", "limit", "offset"):
            clauses.append((word, start, end))
        elif word == "order" and index + 1 < len(words) and words[index + 1][0] == "by":
            clauses.append(("order", start, words[index + 1][2]))
    names = [c[0] for c in clauses]
    if len(set(names)) != len(names) or names != sorted(
        names, key=["select", "where", "order", "limit", "offset"].index
    ):
        raise ValueError("socrata_ambiguous_query_clauses")
    parts = {
        name: query[end : clauses[i + 1][1] if i + 1 < len(clauses) else len(query)].strip()
        for i, (name, _, end) in enumerate(clauses)
    }
    if any(not v for v in parts.values()) or any(
        not re.fullmatch(r"\d+", parts[k]) for k in ("limit", "offset") if k in parts
    ):
        raise ValueError("socrata_invalid_query_clause")
    return projection(parts["select"]), parts.get("where", "")


def soda3_body(body):
    if not isinstance(body, dict) or not isinstance(body.get("query"), str):
        raise ValueError("socrata_query_body_required")
    if set(body) - {
        "query",
        "page",
        "parameters",
        "timeout",
        "includeSystem",
        "includeSynthetic",
        "orderingSpecifier",
    }:
        raise ValueError("socrata_unsupported_query_option")
    if "parameters" in body and not isinstance(body["parameters"], dict):
        raise ValueError("socrata_parameters_must_be_an_object")
    return parse_query(body["query"])


def inspect(discovery, data, url, depth, parent, content_hash):
    from .apis import Candidate

    identified = endpoint(url)
    if not identified or identified[0] != "metadata" or not isinstance(data, dict):
        return False
    dataset = identified[1]
    if data.get("id") != dataset or not isinstance(data.get("columns"), list):
        return False
    origin = f"{urlsplit(url).scheme}://{urlsplit(url).netloc}"
    proof = discovery.graph.proof(url, "socrata_metadata", content_hash=content_hash)
    discovery.graph.nodes[parent].attributes.update(
        platform="socrata", dataset=dataset, title=data.get("name", "")
    )
    if data.get("viewType", "tabular") != "tabular":
        discovery.defer(url, "socrata_non_tabular_asset")
        return True
    discovery.add_api(
        Candidate(origin + f"/resource/{dataset}.json?" + urlencode({"$limit": 1})), url, proof, parent
    )
    discovery.add_api(
        Candidate(origin + f"/api/v3/views/{dataset}/query.json", method="POST", body={"query": "SELECT *"}),
        url,
        proof,
        parent,
    )
    export = discovery.graph.node(
        "download", origin + f"/api/v3/views/{dataset}/export.csv", evidence=proof, declared=True
    )
    discovery.graph.link(parent, export, "declares_socrata_export", proof)
    return True


def inspect_html(discovery, html, url, depth, parent, content_hash):
    match = re.search(r"/(" + ID + r")(?:/|$)", urlsplit(url).path, re.I)
    if match and "socrata" in html.lower():
        origin = f"{urlsplit(url).scheme}://{urlsplit(url).netloc}"
        proof = discovery.graph.proof(url, "socrata_dataset_page", content_hash=content_hash)
        discovery.enqueue(
            origin + f"/api/views/{match[1].lower()}.json",
            depth + 1,
            "data",
            parent,
            "describes_socrata_dataset",
            proof,
        )
