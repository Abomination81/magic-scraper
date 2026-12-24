"""Dependent paths against a real SDK-shaped HTTP fixture and independent SQL data."""

import asyncio
import json
import sqlite3
import sys
import threading

import pytest
from filelock import FileLock

from test_tableau import SDK, tableau_site as tableau_site
from magic_scraper.batch import harvest_batch
from magic_scraper.batch_spec import BatchManifest, BatchRequest, TableauBatchRequest, compile_tableau_batch
from magic_scraper.harvest import HarvestRequest, harvest
from magic_scraper.recipes import CollectionRecipe, recipe_identity
from magic_scraper.tableau_inspect import TableauInspectRequest, inspect_tableau
from magic_scraper.tableau_spec import TableauQuery
from magic_scraper.tableau_walk import TableauWalkRequest, WalkStore, query_for, walk_tableau

AXES = [
    {"kind": "parameter", "name": "Region"},
    {"kind": "filter", "name": "Category"},
    {"kind": "filter", "name": "City"},
]


@pytest.fixture
def dependent_site(tableau_site):
    base, state = tableau_site
    state["dependent"] = True
    start, end = SDK.index(" getFiltersAsync:"), SDK.index("\n};\nexport const TableauEventType")
    state["sdk"] = (
        SDK[:start]
        + """
 getFiltersAsync:async()=>['Category','City'].map(field=>({fieldName:field,filterType:'categorical',
  isAllSelected:!query.filters[field],isExcludeMode:false,appliedValues:(query.filters[field]||[]).map(v=>new Value(v)),
  getDomainAsync:async(type)=>({values:(await call('api-get-categorical-filter-domain',{field,type,query})).map(v=>new Value(v))})}))
"""
        + SDK[end:]
    )
    state["db"].execute("DELETE FROM data WHERE ordinal>=317")
    state["db"].commit()
    return base, state


def request(base, **kwargs):
    options = {"allow_private": True, "browser": "chromium", "delay": 0}
    options.update(kwargs.pop("collection", {}))
    return TableauWalkRequest(
        recipe=kwargs.pop(
            "recipe",
            CollectionRecipe(
                url=base + "/views/Fixture/View", tableau={"sheet": "Dashboard", "worksheet": "Rows"}
            ),
        ),
        axes=kwargs.pop("axes", AXES),
        collection=options,
        identity_paths=["/values/Name"],
        **kwargs,
    )


def read_report(directory):
    return json.loads((directory / "report.json").read_text())


def manifest(directory):
    return BatchManifest.model_validate_json((directory / "manifest.json").read_text())


@pytest.mark.asyncio
async def test_dependent_paths_resume_verify_and_exact_leaf_records(dependent_site, tmp_path):
    base, state = dependent_site
    out = tmp_path / "walk"
    first = await walk_tableau(request(base, max_contexts_per_run=1), out)
    assert first["status"] == "partial" and first["coverage"]["observed_contexts"] == 1
    assert first["coverage"]["contexts"] == 3 and not (out / "manifest.json").exists()
    second = await walk_tableau(request(base, max_contexts_per_run=12), out)
    assert second["coverage"]["phase"] == "verify" and second["coverage"]["verified_contexts"] == 2
    final = await walk_tableau(request(base, max_contexts_per_run=30), out)
    assert final["status"] == "complete", final
    assert final["coverage"]["contexts"] == final["coverage"]["verified_contexts"] == 11
    assert final["coverage"]["leaf_recipes"] == 5
    contexts = {tuple(c["path"]): c["observation"] for c in read_report(out)["contexts"]}

    def values(p):
        return [c["native"] for c in contexts[p]["domain"]["values"]]

    assert values(("all",)) == ["even", "odd"] and values(("north",)) == ["even"]
    assert values(("all", "even")) == ["A", "B"] and values(("all", "odd")) == ["C"]
    assert all(b["type"] == "relevant" for n, b in state["calls"] if n == "api-get-categorical-filter-domain")
    plan = manifest(out)
    assert {tuple(p.selection.values()) for p in plan.partitions} == {
        ("all", "even", "A"),
        ("all", "even", "B"),
        ("all", "odd", "C"),
        ("north", "even", "A"),
        ("north", "even", "B"),
    }
    batch = await harvest_batch(
        BatchRequest(manifest=plan, collection=request(base).collection), tmp_path / "batch"
    )
    assert batch["status"] == "complete", batch
    assert batch["overlap"]["rows"] == 476 and batch["overlap"]["distinct_identities"] == 317
    assert batch["overlap"]["cross_partition_identity_groups"] == 159
    assert batch["overlap"]["conflicting_identity_groups"] == 0
    by_id = {p.id: p.selection for p in plan.partitions}
    seen = set()
    for line in (tmp_path / "batch/records.jsonl").read_text().splitlines():
        row = json.loads(line)
        data = row["record"]["values"]
        i = int(data["Name"].split()[1])
        selection = by_id[row["_batch"]["partition"]]
        city = "A" if i % 4 == 0 else "B" if i % 4 == 2 else "C"
        assert selection["filter:City"] == city
        assert selection["filter:Category"] == data["Category"] == ("even" if i % 2 == 0 else "odd")
        assert selection["parameter:Region"] != "north" or i % 2 == 0
        assert data["Amount"] == i / 10 and data["Nullable"] is None
        seen.add((row["_batch"]["partition"], i))
    assert len(seen) == 476
    before = len(state["calls"])
    assert (await walk_tableau(request(base), out))["metrics"]["requests"] == 0
    assert len(state["calls"]) == before


@pytest.mark.asyncio
async def test_conditional_subset_and_unmatched_requested_choices(dependent_site, tmp_path):
    base, _ = dependent_site
    axes = [AXES[0], {**AXES[1], "values": ["odd"]}]
    done = await walk_tableau(request(base, axes=axes), tmp_path / "some")
    assert done["status"] == "complete" and done["coverage"]["leaf_recipes"] == 1
    assert manifest(tmp_path / "some").partitions[0].selection == {
        "parameter:Region": "all",
        "filter:Category": "odd",
    }
    axes[1]["values"].append("absent")
    partial = await walk_tableau(request(base, axes=axes), tmp_path / "missing")
    assert partial["status"] == "partial" and partial["coverage"]["phase"] == "complete"
    assert partial["unmatched_requested_choices"][0]["unobserved_requested_values"] == ["absent"]
    assert not (tmp_path / "missing/manifest.json").exists()
    assert (tmp_path / "missing/partial-manifest.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", ["max_nodes", "max_domain_values", "max_requests"])
async def test_bounds_resume_without_incomplete_domain_commit(dependent_site, tmp_path, budget):
    base, _ = dependent_site
    partial = await walk_tableau(request(base, axes=AXES[:1], **{budget: 1}), tmp_path)
    assert partial["status"] == "partial" and partial["coverage"]["observed_contexts"] == 0
    assert partial["coverage"]["contexts"] == 1
    final = await walk_tableau(request(base, axes=AXES[:1]), tmp_path)
    assert final["status"] == "complete", final


@pytest.mark.asyncio
async def test_lowered_domain_bound_defers_replayed_prefix(dependent_site, tmp_path):
    base, _ = dependent_site
    await walk_tableau(request(base, axes=AXES[:1], max_contexts_per_run=1), tmp_path)
    partial = await walk_tableau(request(base, axes=AXES[:1], max_domain_values=1), tmp_path)
    assert partial["coverage"]["phase"] == "discover"
    assert any("domain_truncated" in d["reason"] for d in partial["deferred"])
    assert (await walk_tableau(request(base, axes=AXES[:1]), tmp_path))["status"] == "complete"


@pytest.mark.asyncio
async def test_second_pass_detects_changed_domain_and_saves_evidence(dependent_site, tmp_path):
    base, state = dependent_site
    axes = [AXES[1]]
    partial = await walk_tableau(request(base, axes=axes, max_contexts_per_run=3), tmp_path)
    assert partial["coverage"]["phase"] == "verify" and partial["coverage"]["leaf_recipes"] == 2
    state["domain_mode"] = "changed"
    stopped = await walk_tableau(request(base, axes=axes), tmp_path)
    assert stopped["status"] == "partial" and stopped["coverage"]["phase"] == "source_changed"
    proof = json.loads((tmp_path / "source-change.json").read_text())
    assert proof["actual_fingerprint"] != proof["expected_fingerprint"]
    assert not (tmp_path / "manifest.json").exists() and not (tmp_path / "partial-manifest.json").exists()
    assert (await walk_tableau(request(base, axes=axes), tmp_path))["metrics"]["requests"] == 0


@pytest.mark.asyncio
async def test_domain_order_is_not_membership_change(dependent_site, tmp_path):
    base, state = dependent_site
    await walk_tableau(request(base, axes=[AXES[1]], max_contexts_per_run=1), tmp_path)
    state["domain_mode"] = "reordered"
    assert (await walk_tableau(request(base, axes=[AXES[1]]), tmp_path))["status"] == "complete"


@pytest.mark.asyncio
async def test_sdk_filter_order_does_not_change_selection_state(dependent_site, tmp_path):
    base, state = dependent_site
    state["sdk"] = state["sdk"].replace(
        "getFiltersAsync:async()=>['Category','City'].map",
        "getFiltersAsync:async()=>((globalThis.filterOrder=(globalThis.filterOrder||0)+1)%2 ? ['Category','City'] : ['City','Category']).map",
    )
    assert (await walk_tableau(request(base, axes=[AXES[1]]), tmp_path))["status"] == "complete"


@pytest.mark.asyncio
async def test_context_replay_has_its_own_bounded_operation_timeout(dependent_site, tmp_path):
    base, state = dependent_site
    state["domain_delay"] = 0.3
    done = await walk_tableau(
        request(base, axes=[AXES[1]], context_seconds=15, collection={"timeout": 0.2}), tmp_path
    )
    assert done["status"] == "complete", done


@pytest.mark.asyncio
async def test_context_deadline_keeps_uncommitted_node_resumable(dependent_site, tmp_path):
    base, state = dependent_site
    state["domain_delay"] = 1
    partial = await walk_tableau(request(base, axes=[AXES[1]], context_seconds=0.2), tmp_path)
    assert partial["status"] == "partial" and partial["coverage"]["observed_contexts"] == 0
    state["domain_delay"] = 0
    assert (await walk_tableau(request(base, axes=[AXES[1]]), tmp_path))["status"] == "complete"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["empty", "deny", "rate"])
async def test_empty_denied_and_rate_limited_domains_are_not_complete(dependent_site, tmp_path, mode):
    base, state = dependent_site
    state["domain_mode"] = mode
    axes = [AXES[1]]
    partial = await walk_tableau(request(base, axes=axes), tmp_path)
    assert partial["status"] == "partial" and partial["coverage"]["observed_contexts"] == 0
    state["domain_mode"] = None
    if mode in ("rate", "deny"):
        domain_calls = sum(n == "api-get-categorical-filter-domain" for n, _ in state["calls"])
        deferred = await walk_tableau(request(base, axes=axes), tmp_path)
        assert sum(n == "api-get-categorical-filter-domain" for n, _ in state["calls"]) == domain_calls
        if mode == "rate":
            assert deferred["metrics"]["requests"] == 0
        else:
            # Permission gates are route-scoped; public setup assets can still load.
            assert deferred["status"] == "partial"
    if mode == "rate":
        retry = await walk_tableau(request(base, axes=axes, collection={"retry_failed": True}), tmp_path)
        assert retry["metrics"]["requests"] == 0  # Retry-After survives manual retry.
        return
    done = await walk_tableau(request(base, axes=axes, collection={"retry_failed": True}), tmp_path)
    assert done["status"] == "complete", done


@pytest.mark.asyncio
async def test_later_selection_reset_is_detected_and_explicit_order_works(dependent_site, tmp_path):
    base, state = dependent_site
    state["mode"] = "reset_parameter"
    q = {"parameters": {"Region": "north"}, "filters": [{"field": "Category", "values": ["even"]}]}
    recipe = CollectionRecipe(url=base + "/views/Fixture/View", tableau=q)
    bad = await harvest(
        HarvestRequest(recipe=recipe, **request(base).collection.model_dump()), tmp_path / "bad"
    )
    assert (
        bad["status"] == "failed" and bad["records"] == 0 and "parameter_value_not_applied" in bad["reason"]
    )
    q["selection_order"] = [{"kind": "filter", "name": "Category"}, {"kind": "parameter", "name": "Region"}]
    recipe = CollectionRecipe(url=base + "/views/Fixture/View", tableau=q)
    good = await harvest(
        HarvestRequest(recipe=recipe, **request(base).collection.model_dump()), tmp_path / "good"
    )
    assert good["status"] == "complete" and good["records"] == 159


@pytest.mark.asyncio
async def test_saved_observation_and_children_commit_atomically(dependent_site, tmp_path):
    base, _ = dependent_site
    req = request(base, axes=AXES[:1], max_contexts_per_run=1)
    store = WalkStore(tmp_path, req, None)
    store.db.execute(
        "CREATE TRIGGER reject_child BEFORE INSERT ON nodes WHEN NEW.depth=1 BEGIN SELECT RAISE(ABORT,'injected write failure'); END"
    )
    store.db.commit()
    store.db.close()
    with pytest.raises(sqlite3.IntegrityError, match="injected"):
        await walk_tableau(req, tmp_path)
    with sqlite3.connect(tmp_path / "walk.sqlite3") as db:
        assert db.execute("SELECT status,observation FROM nodes").fetchall() == [("pending", None)]
        db.execute("DROP TRIGGER reject_child")
    assert (await walk_tableau(request(base, axes=AXES[:1]), tmp_path))["status"] == "complete"


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["frontier", "body", "verified", "verification", "plan"])
async def test_corruption_rejected_before_network(dependent_site, tmp_path, damage):
    base, state = dependent_site
    req = request(base, axes=AXES[:1])
    assert (await walk_tableau(req, tmp_path))["status"] == "complete"
    if damage == "plan":
        (tmp_path / "walk-plan.json").write_text("{}")
    else:
        with sqlite3.connect(tmp_path / "walk.sqlite3") as db:
            sql = {
                "frontier": "DELETE FROM nodes WHERE depth=1",
                "body": "UPDATE nodes SET observation='{}' WHERE depth=0",
                "verified": "UPDATE nodes SET verified=0 WHERE depth=0",
                "verification": "UPDATE nodes SET verification='{}' WHERE depth=0",
            }[damage]
            db.execute(sql)
    state["calls"].clear()
    with pytest.raises(ValueError):
        await walk_tableau(req, tmp_path)
    assert not state["calls"]


@pytest.mark.asyncio
async def test_lock_and_symlink_rejected(dependent_site, tmp_path):
    base, _ = dependent_site
    with FileLock(tmp_path / "walk.lock"):
        assert (await walk_tableau(request(base), tmp_path))["status"] == "busy"
    (tmp_path / "walk.sqlite3").symlink_to(tmp_path / "other")
    with pytest.raises(ValueError, match="symbolic links"):
        await walk_tableau(request(base), tmp_path)


@pytest.mark.asyncio
async def test_cli_killed_mid_domain_resumes_committed_frontier(dependent_site, tmp_path):
    base, state = dependent_site
    out = tmp_path / "walk"
    req = request(base, max_contexts_per_run=1)
    assert (await walk_tableau(req, out))["coverage"]["observed_contexts"] == 1
    for name, value in (
        ("recipe", req.recipe.model_dump()),
        ("axes", AXES),
        ("options", req.collection.model_dump()),
    ):
        (tmp_path / (name + ".json")).write_text(json.dumps(value))
    state["domain_entered"], state["domain_release"] = threading.Event(), threading.Event()
    command = [
        sys.executable,
        "-m",
        "magic_scraper",
        "walk-tableau",
        "--recipe",
        str(tmp_path / "recipe.json"),
        "--axes",
        str(tmp_path / "axes.json"),
        "--collection-options",
        str(tmp_path / "options.json"),
        "--out",
        str(out),
        "--max-contexts-per-run",
        "30",
        "--identity-path",
        "/values/Name",
    ]
    proc = await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        assert await asyncio.to_thread(state["domain_entered"].wait, 15), (
            "Browser never reached dependent domain"
        )
        proc.kill()
        await proc.communicate()
    finally:
        state["domain_release"].set()
        if proc.returncode is None:
            proc.kill()
            await proc.communicate()
    with sqlite3.connect(out / "walk.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM nodes WHERE observation IS NOT NULL").fetchone()[0] == 1
    resumed = await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    stdout, stderr = await resumed.communicate()
    assert resumed.returncode == 0, stderr.decode() + stdout.decode()
    assert json.loads(stdout)["status"] == "complete" and len(manifest(out).partitions) == 5


@pytest.mark.asyncio
async def test_static_compiler_preserves_explicit_order_when_adding_axis(dependent_site, tmp_path):
    base, _ = dependent_site
    result = await inspect_tableau(
        TableauInspectRequest(
            url=base + "/views/Fixture/View", allow_private=True, browser="chromium", delay=0
        ),
        tmp_path,
    )
    recipe = CollectionRecipe(
        url=base + "/views/Fixture/View",
        tableau={
            "parameters": {"Region": "all"},
            "selection_order": [{"kind": "parameter", "name": "Region"}],
        },
    )
    plan = compile_tableau_batch(
        TableauBatchRequest(recipe=recipe, inventory_file=result["artifacts"]["report.json"], axes=[AXES[1]])
    )
    assert all(
        [s.model_dump() for s in p.recipe.tableau.selection_order] == AXES[:2] for p in plan.partitions
    )


def test_selection_order_validation_and_legacy_identity():
    with pytest.raises(ValueError, match="exactly once"):
        TableauQuery(parameters={"Region": "all"}, selection_order=[{"kind": "filter", "name": "Category"}])
    recipe = CollectionRecipe(
        url="https://example.com/views/Workbook/Sheet", tableau={"parameters": {"Region": "all"}}
    )
    assert "selection_order" not in recipe.model_dump()["tableau"]
    identity = recipe_identity(recipe)
    empty = recipe.model_dump()
    empty["tableau"]["selection_order"] = []
    assert recipe_identity(CollectionRecipe.model_validate(empty)) == identity


def test_fixed_parameter_key_order_cannot_change_a_walks_recipe_identity():
    base = "https://example.com"
    recipes = [
        CollectionRecipe(url=base + "/views/Fixture/View", tableau={"parameters": dict(pairs)})
        for pairs in ([("Z", "z"), ("A", "a")], [("A", "a"), ("Z", "z")])
    ]
    a, b = [request(base, recipe=recipe, axes=[AXES[1]]) for recipe in recipes]
    assert a.identity() == b.identity()
    assert query_for(a, ["even"]) == query_for(b, ["even"])
    assert [s.name for s in query_for(a, ["even"]).selection_order] == ["A", "Z", "Category"]
