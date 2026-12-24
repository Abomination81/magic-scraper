"""Observed Tableau views to verified inventories and concrete reader children."""

from pydantic import Field, field_validator

from .credentials import fingerprint, request_context
from .recipes import CollectionRecipe, canonical
from .sessions import PrepareSessionRequest
from .session_probe import SessionProbe
from .tableau_inventory_spec import TableauInventoryPolicy, TableauInventoryRequest
from .tableau_spec import TableauQuery, is_view
from .urls import safe_url, fetch_url


class AcquisitionTableauPolicy(TableauInventoryPolicy):
    origins: list[str] = Field(default_factory=list, max_length=30)
    max_units_per_run: int = Field(default=20, ge=1, le=100_000)
    session_repairs: list[PrepareSessionRequest] = Field(default_factory=list, max_length=30)
    derive_reader_probes: bool = False

    @field_validator("origins")
    @classmethod
    def origin_list(cls, values):
        from .hub_urls import hub_origin

        return list(dict.fromkeys(hub_origin(v) for v in values))


def enqueue_tableau(a, task):
    if a.request.tableau is None or not a.request.collect_apis or not is_view(task["item"]["url"]):
        return False
    url = task["item"]["url"]
    observed = (
        task["status"] == "tableau"
        or task["status"] == "done"
        and any(
            fetch_url(raw["url"]) == fetch_url(safe_url(url)) and "tableau" in raw.get("request_shape", {})
            for raw in (task.get("report") or {}).get("api_catalog", [])
        )
    )
    if not observed:
        return False
    a.enqueue(
        "tableau",
        {"url": fetch_url(url)},
        {"resource": task["id"], "observed_view": safe_url(url)},
        "discovery",
    )
    return True


def repair_for(a, recipe, *, inventory=False):
    policy = a.request.tableau
    if policy is None:
        return None
    candidates = [*policy.session_repairs]
    if a.request.harvest.session_repair:
        candidates.append(a.request.harvest.session_repair)
    unique = {canonical(x.model_dump()): x for x in candidates}
    context, query = request_context(recipe.url), recipe.tableau or TableauQuery()
    matches, exact = [], []
    for candidate in unique.values():
        probes = [
            p for p in candidate.probes if p.response_kind == "tableau" and request_context(p.url) == context
        ]
        if probes:
            matches.append((candidate, probes))
            if any((p.tableau or TableauQuery()) == query for p in probes):
                exact.append(candidate)
    selected = [x[0] for x in matches] if inventory else exact
    if len(selected) > 1:
        raise ValueError("Multiple Tableau renewal workflows match this read")
    if selected:
        return selected[0]
    if not inventory and policy.derive_reader_probes and matches:
        if len(matches) != 1:
            raise ValueError("Multiple Tableau renewal workflows match this view")
        candidate = matches[0][0]
        # Explicit opt-in retains every original probe and adds only the inventory-selected read.
        probe = SessionProbe(url=recipe.url, response_kind="tableau", tableau=query, min_records=0)
        return PrepareSessionRequest.model_validate(
            {
                **candidate.model_dump(),
                "probes": [p.model_dump() for p in candidate.probes] + [probe.model_dump()],
            }
        )
    return None


def inventory_request(a, job):
    policy = a.request.tableau
    if policy is None:
        raise ValueError("Tableau inventory requires its original acquisition policy")
    values = a.options(a.request.harvest)
    recipe = CollectionRecipe(url=job["spec"]["url"], adapter="tableau")
    repair = repair_for(a, recipe, inventory=True)
    if repair:
        context = request_context(recipe.url)
        probe = next(
            p for p in repair.probes if p.response_kind == "tableau" and request_context(p.url) == context
        )
        recipe = recipe.model_copy(update={"tableau": probe.tableau})
    limits = {k: getattr(policy, k) for k in TableauInventoryPolicy.model_fields}
    values.update(recipe=recipe, inventory=limits, max_pages=policy.max_units_per_run, session_repair=repair)
    return TableauInventoryRequest.model_validate(values)


def inventory_handoffs(a, job, result, artifacts):
    if result.get("status") == "failed":
        return
    receipt = artifacts["operations"]
    for ordinal, row in a.jsonl(receipt["path"]):
        recipe = CollectionRecipe.model_validate(row["recipe"])
        if (
            recipe.url != job["spec"]["url"]
            or recipe.adapter != "tableau"
            or row["id"] != fingerprint(recipe.model_dump())
            or row["inventory_contract"] != result["inventory_contract"]
        ):
            raise ValueError("Tableau inventory operation differs from its observed source contract")
        a.enqueue(
            "api",
            recipe.model_dump(),
            {
                "inventory": job["id"],
                "unit": row["unit"],
                "operation": row["id"],
                "metadata_hash": row["metadata_hash"],
                "inventory_contract": row["inventory_contract"],
                "inventory_artifact": artifacts["inventory"],
                "operations_artifact": receipt,
                "ordinal": ordinal,
            },
            job["id"],
        )
