"""Domain recipe cache with fast-path API recall and self-healing schema drift detection."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import unquote, urlsplit

from . import keychain_results as store
from .artifacts import atomic_write
from .batch import no_symlink
from .models import utcnow
from .urls import digest, origin, safe_url

MAX_SHAPES_PER_HOST = 50
_UUID_OR_HEX = re.compile(
    r"^[0-9a-f]{24,}$|^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I
)


def _recipes_root() -> Path:
    return store.ROOT.parent / "recipes"


def _host_file(host: str) -> Path:
    root = _recipes_root()
    no_symlink(root)
    path = root / f"{digest(host.lower())}.json"
    no_symlink(path)
    return path


def path_shape(url: str) -> str:
    raw = urlsplit(url).path or "/"
    segments = []
    for seg in raw.split("/"):
        if not seg:
            continue
        if seg.isdigit():
            segments.append("{n}")
        elif _UUID_OR_HEX.fullmatch(seg):
            segments.append("{id}")
        else:
            segments.append(seg)
    return "/" + "/".join(segments)


def _extract_field_names(rows: list) -> list[str]:
    if not rows or not isinstance(rows[0], dict):
        return []
    return sorted({k for row in rows[:50] if isinstance(row, dict) for k in row})


def _schema_hash(fields: list[str]) -> str:
    return hashlib.sha256(json.dumps(fields).encode("utf-8")).hexdigest()[:16]


def _load_host_store(host: str) -> dict[str, Any]:
    path = _host_file(host)
    if not path.is_file():
        return {"host": host.lower(), "recipes": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("recipes"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"host": host.lower(), "recipes": {}}


def recall_recipe(url: str) -> dict[str, Any] | None:
    parts = urlsplit(url)
    host = parts.netloc.lower()
    if not host:
        return None
    shape = path_shape(url)
    data = _load_host_store(host)
    recipe = data["recipes"].get(shape)
    # Paths with different IDs, queries or SPA fragments may have the same shape.
    if not isinstance(recipe, dict) or recipe.get("source_digest") != digest(url):
        return None
    api_url = recipe.get("api_url", "")
    if api_url and origin(api_url) != origin(url):
        return None
    return recipe


def record_recipe(
    url: str,
    *,
    kind: str,
    method: str,
    source_tier: str,
    rows: list,
    api_url: str = "",
    row_path: str = "",
    healed: bool = False,
) -> dict[str, Any]:
    parts = urlsplit(url)
    host = parts.netloc.lower()
    if not host or not rows:
        return {}
    shape = path_shape(url)
    root = _recipes_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = _load_host_store(host)
    prev = data["recipes"].get(shape) if isinstance(data["recipes"].get(shape), dict) else None

    fields = _extract_field_names(rows)
    shash = _schema_hash(fields)
    prev_fields = prev.get("fields", []) if prev else []
    dropped = sorted(set(prev_fields) - set(fields)) if prev_fields else []
    added = sorted(set(fields) - set(prev_fields)) if prev_fields else []
    drift = bool(healed or (prev and prev_fields and (dropped or shash != prev.get("schema_hash"))))

    clean_api = safe_url(api_url) if api_url and origin(api_url) == origin(url) else ""
    if "[REDACTED]" in unquote(clean_api):
        clean_api = ""
    entry = {
        "host": host,
        "source_digest": digest(url),
        "path_shape": shape,
        "kind": kind,
        "method": method,
        "source_tier": source_tier,
        "api_url": clean_api,
        "row_path": row_path if clean_api else "",
        "fields": fields[:100],
        "schema_hash": shash,
        "hits": (prev.get("hits", 0) if prev else 0) + 1,
        "updated_at": utcnow(),
    }
    recipes = data["recipes"]
    recipes[shape] = entry
    if len(recipes) > MAX_SHAPES_PER_HOST:
        oldest = sorted(recipes, key=lambda k: recipes[k].get("updated_at", ""))[
            : len(recipes) - MAX_SHAPES_PER_HOST
        ]
        for key in oldest:
            recipes.pop(key, None)
    atomic_write(_host_file(host), json.dumps(data, ensure_ascii=False, indent=2))

    report: dict[str, Any] = {
        "path_shape": shape,
        "hits": entry["hits"],
        "schema_drift": drift,
    }
    if healed:
        report["healed"] = True
    if dropped:
        report["dropped_fields"] = dropped[:20]
    if added and prev:
        report["added_fields"] = added[:20]
    return report
