"""Adaptive planning/collection against real Chromium, HTTP and SQLite sources."""

import asyncio
import json
import sqlite3
import sys

import pytest
from filelock import FileLock

from test_tableau import tableau_site as tableau_site
from test_tableau_walk import dependent_site as dependent_site
from magic_scraper.adaptive import AdaptiveRequest, harvest_adaptive
from magic_scraper.harvest import HarvestRequest, harvest
from magic_scraper.recipes import CollectionRecipe


def request(base, **kwargs):
    return AdaptiveRequest(
        recipe=kwargs.pop(
            "recipe",
            CollectionRecipe(
                url=base + "/views/Fixture/View", tableau={"sheet": "Dashboard", "worksheet": "Rows"}
            ),
        ),
        collection=kwargs.pop("collection", {"allow_private": True, "browser": "chromium", "delay": 0}),
        target_rows=kwargs.pop("target_rows", 100),
        max_probes_per_run=kwargs.pop("max_probes_per_run", 30),
        identity_paths=kwargs.pop("identity_paths", ["/Name"]),
        **kwargs,
    )


def report(path):
    return json.loads((path / "report.json").read_text())


async def reference(base, path):
    req = request(base)
    done = await harvest(HarvestRequest(recipe=req.recipe, **req.collection.model_dump()), path)
    assert done["status"] == "complete" and done["records"] == 317
    return {"path": str(path)}


@pytest.mark.asyncio
async def test_auto_selects_dependent_axes_resumes_and_reconciles(dependent_site, tmp_path):
    base, state = dependent_site
    ref = await reference(base, tmp_path / "reference")
    out = tmp_path / "adaptive"
    first = await harvest_adaptive(request(base, reference=ref, max_probes_per_run=1), out)
    assert first["status"] == "partial" and first["contexts"] == 3 and first["verified_contexts"] == 0
    assert report(out)["nodes"][0]["decision"]["field"] == "Category"
    second = await harvest_adaptive(request(base, reference=ref, max_partitions_per_run=1), out)
    assert second["status"] == "partial" and second["verified_contexts"] == 5 and second["leaf_jobs"] == 3
    final = await harvest_adaptive(request(base, reference=ref), out)
    assert final["accepted"] and final["comparison"]["summary"]["matching_occurrences"] == 317
    assert final["batch"]["overlap"]["rows"] == 317 and len(final["oversized_leaves"]) == 1
    assert all(c["matches"] for c in report(out)["count_checks"])
    assert all(c["matches"] for c in report(out)["leaf_selection_checks"])
    rows = [
        json.loads(line)["record"]["values"]
        for line in (out / "batch/records.jsonl").read_text().splitlines()
    ]
    assert sorted(rows, key=lambda r: r["Name"]) == [
        {
            "Name": f"Name {i:05}",
            "Category": "even" if i % 2 == 0 else "odd",
            "Amount": i / 10,
            "Nullable": None,
        }
        for i in range(317)
    ]
    before = len(state["calls"])
    reuse = await harvest_adaptive(request(base, reference=ref), out)
    assert reuse["accepted"] and reuse["metrics"]["requests"] == 0 and len(state["calls"]) == before
    assert reuse["comparison"]["metrics"]["indexed_rows_this_run"] == 0


@pytest.mark.asyncio
async def test_fixed_selection_preserved_and_only_remaining_axis_used(dependent_site, tmp_path):
    base, _ = dependent_site
    req = request(
        base,
        recipe=CollectionRecipe(
            url=base + "/views/Fixture/View",
            tableau={
                "sheet": "Dashboard",
                "worksheet": "Rows",
                "parameters": {"Region": "all"},
                "filters": [{"field": "Category", "values": ["even"]}],
            },
        ),
    )
    done = await harvest_adaptive(req, tmp_path)
    assert done["accepted"] and done["leaf_jobs"] == 2 and done["batch"]["overlap"]["rows"] == 159
    assert report(tmp_path)["nodes"][0]["decision"]["field"] == "City"
    assert all(
        json.loads(line)["record"]["values"]["Category"] == "even"
        for line in (tmp_path / "batch/records.jsonl").read_text().splitlines()
    )


@pytest.mark.asyncio
async def test_null_domain_uses_observed_formatted_input_and_native_readback(dependent_site, tmp_path):
    base, state = dependent_site
    state["db"].execute("UPDATE data SET category='%null%' WHERE category='odd'")
    state["db"].commit()
    state["sdk"] = state["sdk"].replace(
        "this.raw===null?'Null'", "(this.raw===null||this.raw==='%null%')?'Null'"
    )
    state["sdk"] = state["sdk"].replace(
        "else query.filters[field]=values;", "else query.filters[field]=values.map(v=>v==='Null'?'%null%':v);"
    )
    done = await harvest_adaptive(request(base, target_rows=160), tmp_path)
    assert done["accepted"] and done["batch"]["overlap"]["rows"] == 317
    assert any(name == "categorical-filter" and body["values"] == ["Null"] for name, body in state["calls"])
    assert not any(
        name == "categorical-filter" and body["values"] == ["%null%"] for name, body in state["calls"]
    )
    values = [
        json.loads(line)["record"]["values"]["Category"]
        for line in (tmp_path / "batch/records.jsonl").read_text().splitlines()
    ]
    assert values.count("%null%") == 158 and values.count("even") == 159


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options", [{"max_depth": 0}, {"max_domain_values": 1}, {"candidate_filters": ["City"]}]
)
async def test_bounded_or_selected_axes_retain_all_rows(dependent_site, tmp_path, options):
    base, _ = dependent_site
    done = await harvest_adaptive(request(base, **options), tmp_path)
    assert done["accepted"] and done["batch"]["overlap"]["rows"] == 317
    if "candidate_filters" in options:
        assert report(tmp_path)["nodes"][0]["decision"]["field"] == "City"
    else:
        assert done["leaf_jobs"] == 1 and done["oversized_leaves"]


@pytest.mark.asyncio
async def test_node_and_request_bounds_resume_without_partial_children(dependent_site, tmp_path):
    base, _ = dependent_site
    partial = await harvest_adaptive(request(base, max_nodes=1), tmp_path)
    assert partial["contexts"] == 1 and not report(tmp_path)["nodes"][0]["total"]
    partial = await harvest_adaptive(request(base, max_requests=1), tmp_path)
    assert partial["status"] == "partial" and partial["metrics"]["requests"] <= 1
    assert (await harvest_adaptive(request(base), tmp_path))["accepted"]


@pytest.mark.asyncio
async def test_verification_detects_changed_source_and_withdraws_manifest(dependent_site, tmp_path):
    base, state = dependent_site
    await harvest_adaptive(request(base, max_probes_per_run=1), tmp_path)
    state["db"].execute("DELETE FROM data WHERE ordinal=0")
    state["db"].commit()
    changed = await harvest_adaptive(request(base), tmp_path)
    assert changed["phase"] == "source_changed" and not changed["accepted"]
    assert not (tmp_path / "manifest.json").exists() and (tmp_path / "source-change.json").exists()
    assert (await harvest_adaptive(request(base), tmp_path))["metrics"]["requests"] == 0


@pytest.mark.asyncio
async def test_ignored_partition_changes_count_and_preserves_overlap(dependent_site, tmp_path):
    base, state = dependent_site
    state["sdk"] = state["sdk"].replace("{mode,size,query}", "{mode,size,query:{...query,filters:{}}}")
    done = await harvest_adaptive(request(base, max_depth=1), tmp_path)
    assert done["status"] == "incomplete" and not done["accepted"]
    assert not done["checks"]["parent_child_counts"]
    assert done["batch"]["overlap"]["rows"] == 634
    assert done["batch"]["overlap"]["distinct_identities"] == 317


@pytest.mark.asyncio
async def test_reference_finds_same_count_changed_value(dependent_site, tmp_path):
    base, state = dependent_site
    ref = await reference(base, tmp_path / "reference")
    out = tmp_path / "adaptive"
    partial = await harvest_adaptive(
        request(base, reference=ref, target_rows=160, max_partitions_per_run=1), out
    )
    assert partial["status"] == "partial" and partial["verified_contexts"] == 3
    state["db"].execute("UPDATE data SET amount=999 WHERE ordinal=1")
    state["db"].commit()
    final = await harvest_adaptive(request(base, reference=ref, target_rows=160), out)
    assert final["status"] == "incomplete" and final["checks"]["parent_child_counts"]
    assert final["comparison"]["summary"]["matching_occurrences"] == 316
    changes = [json.loads(s) for s in (out / "comparison/field-differences.jsonl").read_text().splitlines()]
    assert changes[0]["path"] == "/Amount" and changes[0]["candidate"]["value"] == 999


@pytest.mark.asyncio
async def test_collected_leaf_metadata_must_match_planning(dependent_site, tmp_path):
    base, state = dependent_site
    partial = await harvest_adaptive(request(base, target_rows=160, max_partitions_per_run=1), tmp_path)
    assert partial["verified_contexts"] == 3 and not partial["accepted"]
    state["sdk"] = state["sdk"].replace("Fixture workbook", "Different workbook")
    final = await harvest_adaptive(request(base, target_rows=160), tmp_path)
    assert final["status"] == "incomplete" and final["checks"]["parent_child_counts"]
    assert not final["checks"]["leaf_selection_metadata"]


@pytest.mark.asyncio
async def test_rate_limit_persists_without_reissuing_probes(dependent_site, tmp_path):
    base, state = dependent_site
    state["domain_mode"] = "rate"
    first = await harvest_adaptive(request(base), tmp_path)
    assert not first["accepted"]
    state["domain_mode"] = None
    before = len(state["calls"])
    again = await harvest_adaptive(
        request(
            base, collection={"allow_private": True, "browser": "chromium", "delay": 0, "retry_failed": True}
        ),
        tmp_path,
    )
    assert not again["accepted"] and again["metrics"]["requests"] == 0
    assert len(state["calls"]) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("require_complete", [True, False])
async def test_raw_reference_requires_explicit_completion_policy(dependent_site, tmp_path, require_complete):
    base, _ = dependent_site
    await reference(base, tmp_path / "reference")
    req = request(
        base,
        target_rows=1000,
        reference={"path": str(tmp_path / "reference/records.jsonl"), "record_path": "/values"},
        require_complete_reference=require_complete,
    )
    done = await harvest_adaptive(req, tmp_path / "adaptive")
    assert done["comparison"]["summary"]["matching_occurrences"] == 317
    assert done["accepted"] is not require_complete


@pytest.mark.asyncio
async def test_unknown_candidate_and_identity_requirements(dependent_site, tmp_path):
    base, _ = dependent_site
    unknown = await harvest_adaptive(request(base, candidate_filters=["Absent"]), tmp_path / "absent")
    assert not unknown["accepted"] and "not_found" in unknown["deferred"][0]["reason"]
    missing = await harvest_adaptive(
        request(base, target_rows=1000, identity_paths=["/Absent"]), tmp_path / "identity"
    )
    assert not missing["accepted"] and not missing["checks"]["identity_values_present"]


@pytest.mark.asyncio
async def test_locks_symlinks_and_changed_contract_preserve_certificate(dependent_site, tmp_path):
    base, _ = dependent_site
    out = tmp_path / "job"
    out.mkdir()
    with FileLock(out / "adaptive.lock"):
        assert (await harvest_adaptive(request(base), out))["status"] == "busy"
    await harvest_adaptive(request(base, target_rows=1000), out)
    saved = (out / "report.json").read_bytes()
    with pytest.raises(ValueError, match="contract"):
        await harvest_adaptive(request(base, target_rows=999), out)
    assert (out / "report.json").read_bytes() == saved
    link = tmp_path / "link"
    link.symlink_to(out, target_is_directory=True)
    with pytest.raises(ValueError, match="symbolic links"):
        await harvest_adaptive(request(base), link)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE nodes SET body_hash='bad' WHERE parent IS NULL",
        "DELETE FROM nodes WHERE parent IS NOT NULL",
        "UPDATE nodes SET verified=1 WHERE parent IS NULL",
    ],
)
async def test_corrupt_checkpoints_fail_before_network(dependent_site, tmp_path, sql):
    base, state = dependent_site
    await harvest_adaptive(request(base, max_probes_per_run=1), tmp_path)
    with sqlite3.connect(tmp_path / "adaptive.sqlite3") as db:
        db.execute(sql)
    before = len(state["calls"])
    with pytest.raises(ValueError):
        await harvest_adaptive(request(base), tmp_path)
    assert len(state["calls"]) == before


@pytest.mark.asyncio
async def test_transaction_rollback_does_not_commit_incomplete_tree(dependent_site, tmp_path):
    base, _ = dependent_site
    await harvest_adaptive(request(base, max_nodes=1), tmp_path)
    with sqlite3.connect(tmp_path / "adaptive.sqlite3") as db:
        db.execute(
            "CREATE TRIGGER fail_child BEFORE INSERT ON nodes WHEN NEW.parent IS NOT NULL BEGIN SELECT RAISE(ABORT,'injected'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="injected"):
        await harvest_adaptive(request(base), tmp_path)
    with sqlite3.connect(tmp_path / "adaptive.sqlite3") as db:
        assert db.execute("SELECT status,observation FROM nodes").fetchall() == [("pending", None)]
        db.execute("DROP TRIGGER fail_child")
    assert (await harvest_adaptive(request(base), tmp_path))["accepted"]


@pytest.mark.asyncio
async def test_killed_cli_resumes_persisted_tree(dependent_site, tmp_path):
    base, _ = dependent_site
    spec = tmp_path / "request.json"
    out = tmp_path / "job"
    spec.write_text(request(base).model_dump_json())
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "magic_scraper",
        "harvest-adaptive",
        "--spec",
        str(spec),
        "--out",
        str(out),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(30):
            while True:
                path = out / "adaptive.sqlite3"
                if path.exists():
                    try:
                        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
                            committed = db.execute(
                                "SELECT count(*) FROM nodes WHERE observation IS NOT NULL"
                            ).fetchone()[0]
                        if committed:
                            break
                    except sqlite3.OperationalError:
                        pass
                assert process.returncode is None
                await asyncio.sleep(0.01)
        process.kill()
        await process.wait()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    final = await harvest_adaptive(request(base), out)
    assert final["accepted"] and final["batch"]["overlap"]["rows"] == 317
    assert final["metrics"]["probes_this_run"] < 10
