"""Recognize explicit Hub repository links without probing arbitrary host paths."""

import re
from urllib.parse import parse_qsl, unquote, urlsplit

from .urls import normalize_url


def hub_origin(value):
    value = normalize_url(value)
    p = urlsplit(value)
    if p.path != "/" or p.query or p.fragment:
        raise ValueError("Hub origin must not contain a path, query or fragment")
    return value.rstrip("/")


def repository_link(url, origins):
    """Return source identity plus observed path; unsupported/ambiguous routes stay ordinary links."""
    p = urlsplit(url)
    base = f"{p.scheme}://{p.netloc}"
    if base not in origins or p.username or p.password:
        return None
    query = parse_qsl(p.query, keep_blank_values=True)
    if any(k not in {"download", "raw"} or v not in {"true", "1"} for k, v in query):
        return None
    if len(dict(query)) != len(query):
        return None
    raw = p.path.strip("/").split("/")
    kind = {"datasets": "dataset", "spaces": "space"}.get(raw[0], "model")
    if kind != "model":
        raw = raw[1:]
    elif raw[0] in {
        "api",
        "docs",
        "blog",
        "collections",
        "organizations",
        "settings",
        "models",
        "join",
        "login",
        "learn",
        "pricing",
        "support",
        "enterprise",
        "security",
        "terms",
        "privacy",
        "hardware",
        "brand",
        "notifications",
        "search",
        "jobs",
        "inference",
        "posts",
        "discussions",
        "papers",
    }:
        return None
    # Bare single-segment IDs can also be user/organization pages. Do not guess.
    if len(raw) < 2 or any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", x) for x in raw[:2]):
        return None
    repo = "/".join(raw[:2])
    if ".." in repo or "--" in repo or any(x.endswith((".git", ".", "-")) for x in raw[:2]):
        return None
    revision, path, view = "main", "", "repository"
    if len(raw) > 2:
        view = raw[2]
        if view not in {"tree", "blob", "resolve", "raw"} or len(raw) < 4:
            return None
        revision = unquote(raw[3])
        # Slash-containing branch names must be encoded in the revision segment.
        # Handle the Hub's well-known refs/pr/N and refs/convert/parquet forms too.
        offset = 4
        if raw[3] == "refs":
            if len(raw) >= 6 and (raw[4] == "pr" and raw[5].isdigit() or raw[4:6] == ["convert", "parquet"]):
                revision, offset = "/".join(raw[3:6]), 6
            else:
                return None
        path = "/".join(unquote(x) for x in raw[offset:])
        if view != "tree" and not path:
            return None
        if not revision or any(c in revision for c in "\\?#") or any(ord(c) < 32 for c in revision):
            return None
        if any(x in {"", ".", ".."} for x in revision.split("/")):
            return None
        if path and (
            "\\" in path
            or any(ord(c) < 32 for c in path)
            or any(x in {"", ".", ".."} for x in path.split("/"))
        ):
            return None
    return dict(hub_url=base, repo_type=kind, repo_id=repo, revision=revision, observed_path=path, view=view)
