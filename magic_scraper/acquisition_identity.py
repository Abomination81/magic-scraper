"""Scoped numeric request identities with evidence-checked legacy migration."""

import copy
import itertools
import re
from pydantic import BaseModel
from .batch_spec import digest
from .recipes import canonical


def typed_floats(model, path=()):
    for name, field in type(model).model_fields.items():
        value = getattr(model, name)
        if field.annotation is float and isinstance(value, (int, float)) and not isinstance(value, bool):
            yield path + (name,), field.default, value
        elif isinstance(value, BaseModel):
            yield from typed_floats(value, path + (name,))
        elif isinstance(value, list):
            for index, child in enumerate(value):
                if isinstance(child, BaseModel):
                    yield from typed_floats(child, path + (name, index))


def parent_at(value, path):
    for key in path[:-1]:
        value = value[key]
    if path[-1] not in value:
        raise KeyError(path[-1])
    return value


def numeric_forms(model, value):
    normalized = copy.deepcopy(value)
    variants = []
    for path, default, number in typed_floats(model):
        try:
            parent = parent_at(normalized, path)
        except (KeyError, IndexError, TypeError):
            continue
        parent[path[-1]] = float(number)
        if type(default) is int and number == default:
            variants.append((path, default))
    return normalized, variants


def matches_legacy(value, normalized, variants, previous):
    if not isinstance(previous, str) or not re.fullmatch(r"[a-f0-9]{64}", previous):
        raise ValueError("Acquisition checkpoint identity digest corrupt")
    if previous in {digest(canonical(value)), digest(canonical(normalized))}:
        return True
    if len(variants) > 8:
        raise ValueError("Legacy acquisition numeric migration exceeds candidate bound")
    for choices in itertools.product((False, True), repeat=len(variants)):
        candidate = copy.deepcopy(value)
        for (path, default), as_float in zip(variants, choices):
            parent_at(candidate, path)[path[-1]] = float(default) if as_float else default
        if digest(canonical(candidate)) == previous:
            return True
    return False


def discovery_revision(request, previous):
    value = request.model_dump(exclude={"imports"})
    normalized, variants = numeric_forms(request, value)
    current = digest(canonical(normalized))
    if previous is None:
        return current, True
    return current, not matches_legacy(value, normalized, variants, previous)


def contract(request, profile_identity, old=None):
    from .acquisition_spec import semantic

    value = semantic(request.model_dump())
    normalized, variants = numeric_forms(request, value)
    current = dict(codec=2, request=digest(canonical(normalized)), profile_identity=profile_identity)
    if old is None or old == current:
        return current
    if (
        not isinstance(old, dict)
        or set(old) != set(current)
        or old.get("codec") != 1
        or old.get("profile_identity") != profile_identity
    ):
        raise ValueError(
            "Acquisition scope, extraction policy or profile identity changed; use a new directory"
        )
    if matches_legacy(value, normalized, variants, old["request"]):
        return current
    raise ValueError("Acquisition scope, extraction policy or profile identity changed; use a new directory")
