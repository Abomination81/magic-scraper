"""Batch behavior using real Tableau HTTP/browser jobs and durable SQLite state."""

import asyncio
import json
import sqlite3
import sys

import pytest
from filelock import FileLock

from test_tableau import tableau_site as tableau_site
from test_harvest import api as api
from magic_scraper.batch import BatchStore, harvest_batch
from magic_scraper.batch_spec import (
    BatchManifest,
    BatchRequest,
    TableauBatchRequest,
    compile_tableau_batch,
    read_json,
)
from magic_scraper.recipes import CollectionRecipe
from magic_scraper.tableau_inspect import TableauInspectRequest, inspect_tableau


async def plan(base, directory, axes=None, **kwargs):
    result = await inspect_tableau(
        TableauInspectRequest(
            url=base + "/views/Fixture/View", allow_private=True, browser="chromium", delay=0
        ),
        directory,
    )
    recipe = CollectionRecipe(
        url=base + "/views/Fixture/View", tableau={"sheet": "Dashboard", "worksheet": "Rows"}
    )
    return compile_tableau_batch(
        TableauBatchRequest(
            recipe=recipe,
            inventory_file=result["artifacts"]["report.json"],
            axes=axes or [{"kind": "filter", "name": "Category"}],
            **kwargs,
        )
    )


def request(manifest, **kwargs):
    options = {"allow_private": True, "browser": "chromium", "delay": 0}
    options.update(kwargs.pop("collection", {}))
    return BatchRequest(manifest=manifest, collection=options, **kwargs)


def rows(directory):
    return [json.loads(line) for line in (directory / "records.jsonl").read_text().splitlines()]


def small(state):
    state["db"].execute("DELETE FROM data WHERE ordinal>=121")
    state["db"].commit()


@pytest.mark.asyncio
async def test_inspected_partitions_resume_and_exact_disjoint_union(tableau_site, tmp_path):
    base, _ = tableau_site
    manifest = await plan(base, tmp_path / "inspect", identity_paths=["/values/Name"])
    assert len(manifest.partitions) == 2
    output = tmp_path / "batch"
    first = await harvest_batch(
        request(manifest, max_partitions_per_run=1, collection={"max_pages": 2}), output
    )
    assert first["status"] == "partial" and first["harvested_records"] == 74
    assert first["completed_partitions"] == 0 and first["artifacts"]["dataset"]["rows"] == 0
    second = await harvest_batch(request(manifest, max_partitions_per_run=1), output)
    assert second["status"] == "partial" and second["completed_partitions"] == 1
    assert second["overlap"]["rows"] == 1254
    final = await harvest_batch(request(manifest), output)
    assert final["status"] == "complete" and final["completed_partitions"] == 2
    assert final["overlap"]["distinct_identities"] == 2507
    assert final["overlap"]["cross_partition_identity_groups"] == 0
    data = rows(output)
    assert sorted(r["record"]["values"]["Name"] for r in data) == [f"Name {i:05}" for i in range(2507)]
    assert {r["_batch"]["partition"] for r in data} == {p.id for p in manifest.partitions}
    catalog = json.loads((output / "partition-catalog.json").read_text())
    assert catalog == [
        {"id": p.id, "ordinal": i, "selection": p.selection} for i, p in enumerate(manifest.partitions)
    ]
    reused = await harvest_batch(request(manifest), output)
    assert reused["metrics"]["requests"] == 0 and reused["metrics"]["partitions_attempted"] == 0
    assert reused["artifacts"]["dataset"]["sha256"] == final["artifacts"]["dataset"]["sha256"]


@pytest.mark.asyncio
async def test_overlapping_parameter_values_keep_every_occurrence(tableau_site, tmp_path):
    base, state = tableau_site
    small(state)
    manifest = await plan(
        base,
        tmp_path / "inspect",
        axes=[{"kind": "parameter", "name": "Region"}],
        identity_paths=["/values/Amount"],
    )
    result = await harvest_batch(request(manifest), tmp_path / "batch")
    assert result["status"] == "complete" and result["overlap"]["rows"] == 242
    assert result["overlap"]["distinct_identities"] == 121
    assert result["overlap"]["cross_partition_identity_groups"] == 121
    assert result["overlap"]["cross_partition_content_groups"] == 121
    assert result["overlap"]["conflicting_identity_groups"] == 0
    applied = [body["value"] for name, body in state["calls"] if name == "set-parameter-value"]
    assert "Northern region" in applied and "north" not in applied


@pytest.mark.asyncio
async def test_identity_conflict_is_reported_without_discarding_rows(tableau_site, tmp_path):
    base, state = tableau_site
    small(state)
    manifest = await plan(
        base,
        tmp_path / "inspect",
        axes=[{"kind": "parameter", "name": "Region"}],
        identity_paths=["/values/Amount"],
    )
    out = tmp_path / "batch"
    first = await harvest_batch(request(manifest, max_partitions_per_run=1), out)
    assert first["completed_partitions"] == 1
    state["db"].execute("UPDATE data SET name='Changed name' WHERE ordinal=10")
    state["db"].commit()
    final = await harvest_batch(request(manifest), out)
    assert final["status"] == "complete" and final["overlap"]["conflicting_identity_groups"] == 1
    assert final["overlap"]["cross_partition_content_groups"] == 120
    assert len(rows(out)) == 242


@pytest.mark.asyncio
async def test_cartesian_bounds_subsets_and_fixed_selections(tableau_site, tmp_path):
    base, _ = tableau_site
    axes = [{"kind": "parameter", "name": "Region"}, {"kind": "filter", "name": "Category"}]
    manifest = await plan(base, tmp_path / "inspect", axes=axes)
    assert len(manifest.partitions) == 4
    report = tmp_path / "inspect/report.json"
    base_recipe = manifest.partitions[0].recipe.model_copy(update={"expected_count": 999})
    with pytest.raises(ValueError, match="product 4"):
        compile_tableau_batch(
            TableauBatchRequest(recipe=base_recipe, inventory_file=str(report), axes=axes, max_partitions=3)
        )
    sub = compile_tableau_batch(
        TableauBatchRequest(
            recipe=base_recipe,
            inventory_file=str(report),
            axes=[{"kind": "parameter", "name": "Region", "values": ["north"]}],
        )
    )
    assert len(sub.partitions) == 1 and sub.partitions[0].recipe.expected_count is None
    assert sub.partitions[0].recipe.tableau.filters == base_recipe.tableau.filters
    assert sub.partitions[0].recipe.tableau.parameters == {"Region": "north"}
    with pytest.raises(ValueError, match="native values"):
        compile_tableau_batch(
            TableauBatchRequest(
                recipe=base_recipe,
                inventory_file=str(report),
                axes=[{"kind": "parameter", "name": "Region", "values": ["Northern region"]}],
            )
        )
    with pytest.raises(ValueError, match="Duplicate partition axis"):
        compile_tableau_batch(
            TableauBatchRequest(recipe=base_recipe, inventory_file=str(report), axes=[axes[0], axes[0]])
        )


@pytest.mark.asyncio
async def test_truncated_domain_requires_explicit_subset(tableau_site, tmp_path):
    base, _ = tableau_site
    result = await inspect_tableau(
        TableauInspectRequest(
            url=base + "/views/Fixture/View",
            allow_private=True,
            browser="chromium",
            delay=0,
            max_domain_values=1,
        ),
        tmp_path / "inspect",
    )
    request_data = {
        "recipe": {"url": base + "/views/Fixture/View"},
        "inventory_file": result["artifacts"]["report.json"],
        "axes": [{"kind": "filter", "name": "Category"}],
    }
    with pytest.raises(ValueError, match="Truncated domain"):
        compile_tableau_batch(TableauBatchRequest(**request_data))
    request_data["axes"][0]["values"] = ["even"]
    manifest = compile_tableau_batch(TableauBatchRequest(**request_data))
    assert manifest.evidence["axes"][0]["source_truncated"]
    assert manifest.evidence["axes"][0]["observed_count"] == 2
    assert len(manifest.partitions) == 1


@pytest.mark.asyncio
async def test_global_record_limit_can_resume_without_dropping_children(tableau_site, tmp_path):
    base, state = tableau_site
    small(state)
    manifest = await plan(base, tmp_path / "inspect")
    out = tmp_path / "batch"
    partial = await harvest_batch(request(manifest, max_records=70), out)
    assert partial["status"] == "partial" and partial["harvested_records"] <= 70
    final = await harvest_batch(request(manifest, max_records=200), out)
    assert final["status"] == "complete" and final["harvested_records"] == 121


@pytest.mark.asyncio
async def test_shared_origin_cooldown_blocks_later_partitions(tableau_site, tmp_path):
    base, state = tableau_site
    small(state)
    manifest = await plan(base, tmp_path / "inspect")
    state["mode"] = "rate_once"
    out = tmp_path / "batch"
    partial = await harvest_batch(request(manifest), out)
    assert partial["status"] == "partial" and partial["metrics"]["partitions_attempted"] == 1
    assert any(d["reason"] == "access:rate_limited" for d in partial["deferred"])
    # Extend the observed cooldown, avoiding a timing-dependent sleep in this check.
    with sqlite3.connect(out / "batch.sqlite3") as db:
        access = json.loads(db.execute("SELECT value FROM meta WHERE key='access'").fetchone()[0])
        for v in access.values():
            v["retry_at"] = 9999999999
        db.execute("UPDATE meta SET value=? WHERE key='access'", (json.dumps(access),))
    blocked = await harvest_batch(request(manifest), out)
    assert blocked["metrics"]["requests"] == 0 and blocked["metrics"]["partitions_attempted"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["index", "child", "partition_inventory"])
async def test_tampered_completed_batch_is_not_success(tableau_site, tmp_path, target):
    base, state = tableau_site
    small(state)
    manifest = await plan(base, tmp_path / "inspect")
    out = tmp_path / "batch"
    assert (await harvest_batch(request(manifest), out))["status"] == "complete"
    if target == "child":
        path = out / "jobs" / manifest.partitions[0].id / "job.sqlite3"
        with sqlite3.connect(path) as db:
            db.execute("UPDATE records SET body_hash='bad' WHERE ordinal=1")
        result = await harvest_batch(request(manifest), out)
        assert result["status"] == "partial"
    else:
        with sqlite3.connect(out / "batch.sqlite3") as db:
            if target == "index":
                db.execute("UPDATE observations SET identity_key='bad' WHERE ordinal=1")
            else:
                db.execute("DELETE FROM partitions WHERE ordinal=1")
        with pytest.raises(ValueError, match="index|inventory|matching partition"):
            await harvest_batch(request(manifest), out)


@pytest.mark.asyncio
async def test_import_transaction_rollback_reuses_child_without_requests(tableau_site, tmp_path, monkeypatch):
    base, state = tableau_site
    small(state)
    manifest = await plan(
        base, tmp_path / "inspect", axes=[{"kind": "filter", "name": "Category", "values": ["even"]}]
    )
    out = tmp_path / "batch"
    original = BatchStore.rows

    def broken(self, part):
        for item in original(self, part):
            yield item
            if item[0] == 4:
                raise RuntimeError("injected after index writes")

    monkeypatch.setattr(BatchStore, "rows", broken)
    with pytest.raises(RuntimeError, match="injected"):
        await harvest_batch(request(manifest), out)
    with sqlite3.connect(out / "batch.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM observations").fetchone()[0] == 0
        assert db.execute("SELECT dataset_hash FROM partitions").fetchone()[0] is None
    monkeypatch.setattr(BatchStore, "rows", original)
    final = await harvest_batch(request(manifest), out)
    assert final["status"] == "complete" and final["metrics"]["requests"] == 0
    assert final["overlap"]["rows"] == 61


@pytest.mark.asyncio
async def test_manifest_changes_symlinks_and_locks(tableau_site, tmp_path):
    base, state = tableau_site
    small(state)
    manifest = await plan(base, tmp_path / "inspect")
    out = tmp_path / "batch"
    out.mkdir()
    with FileLock(out / "batch.lock"):
        assert (await harvest_batch(request(manifest), out))["status"] == "busy"
    await harvest_batch(request(manifest, max_partitions_per_run=1), out)
    changed = manifest.model_copy(deep=True)
    changed.identity_paths = ["/values/Name"]
    with pytest.raises(ValueError, match="manifest or access identity changed"):
        await harvest_batch(request(changed), out)
    target = out / "jobs" / manifest.partitions[1].id
    target.symlink_to(out / "jobs" / manifest.partitions[0].id, target_is_directory=True)
    with pytest.raises(ValueError, match="symbolic links"):
        await harvest_batch(request(manifest), out)


@pytest.mark.asyncio
async def test_empty_partition_is_complete_and_missing_ids_are_explicit(tableau_site, tmp_path):
    base, state = tableau_site
    small(state)
    state["db"].execute("DELETE FROM data WHERE category='odd'")
    state["db"].commit()
    manifest = await plan(base, tmp_path / "inspect", identity_paths=["/values/Nullable"])
    result = await harvest_batch(request(manifest), tmp_path / "batch")
    assert result["status"] == "complete" and result["completed_partitions"] == 2
    assert result["overlap"]["rows"] == 61 and result["overlap"]["missing_identity_rows"] == 61
    assert result["overlap"]["distinct_identities"] == 0


@pytest.mark.asyncio
async def test_cli_plan_and_batch_end_to_end(tableau_site, tmp_path):
    base, state = tableau_site
    small(state)
    manifest = await plan(base, tmp_path / "inspect")
    recipe = tmp_path / "recipe.json"
    recipe.write_text(manifest.partitions[0].recipe.model_dump_json())
    axes = tmp_path / "axes.json"
    axes.write_text('[{"kind":"filter","name":"Category"}]')
    options = tmp_path / "options.json"
    options.write_text('{"allow_private":true,"browser":"chromium","delay":0}')
    target = tmp_path / "manifest.json"

    async def cli(*args):
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "magic_scraper",
            *map(str, args),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        assert process.returncode == 0, stderr.decode()
        return json.loads(stdout)

    planned = await cli(
        "plan-tableau",
        "--inventory",
        tmp_path / "inspect/report.json",
        "--recipe",
        recipe,
        "--axes",
        axes,
        "--out",
        target,
    )
    assert planned["partitions"] == 2
    result = await cli("harvest-batch", target, "--collection-options", options, "--out", tmp_path / "batch")
    assert result["status"] == "complete" and result["overlap"]["rows"] == 121


def test_invalid_manifest_input_and_bounded_files(tmp_path):
    recipe = {"url": "https://example.com/data"}
    with pytest.raises(ValueError, match="Duplicate collection"):
        BatchManifest(partitions=[{"recipe": recipe}, {"recipe": recipe}])
    with pytest.raises(ValueError, match="JSON Pointers"):
        BatchManifest(partitions=[{"recipe": recipe}], identity_paths=["id"])
    path = tmp_path / "bad.json"
    path.write_text(" " * 20)
    with pytest.raises(ValueError, match="byte limit"):
        read_json(path, 10)
    path.write_text('{"a":1,"a":2}')
    with pytest.raises(ValueError, match="Duplicate JSON"):
        read_json(path)
    path.write_text('{"a":NaN}')
    with pytest.raises(ValueError, match="Nonfinite"):
        read_json(path)


@pytest.mark.asyncio
async def test_domain_integrity_and_foreign_inventory_rejected(tableau_site, tmp_path):
    base, _ = tableau_site
    manifest = await plan(base, tmp_path / "inspect")
    path = tmp_path / "inspect/report.json"
    original = path.read_text()
    settings = {
        "recipe": manifest.partitions[0].recipe,
        "inventory_file": str(path),
        "axes": [{"kind": "filter", "name": "Category"}],
    }
    for problem, error in [
        ("count", "count disagrees"),
        ("duplicate", "Duplicate native"),
        ("foreign", "same published URL"),
    ]:
        report = json.loads(original)
        domain = report["inventory"]["sheets"][0]["worksheets"][0]["filters"]["value"][0]["domain"]["value"]
        if problem == "count":
            domain["count"] = 3
        elif problem == "duplicate":
            domain["values"][1] = domain["values"][0]
        else:
            report["url"] = "https://example.com/views/Other/View"
        path.write_text(json.dumps(report))
        with pytest.raises(ValueError, match=error):
            compile_tableau_batch(TableauBatchRequest(**settings))


@pytest.mark.asyncio
async def test_failed_partition_preserves_other_completed_data(api, tmp_path):
    base, state = api
    state["total"] = 121
    manifest = BatchManifest(
        partitions=[
            {"recipe": {"url": base + "/error"}},
            {"recipe": {"url": base + "/offset?offset=0&limit=40"}},
        ]
    )
    result = await harvest_batch(request(manifest), tmp_path / "batch")
    assert result["status"] == "partial" and result["completed_partitions"] == 1
    assert result["overlap"]["rows"] == 121
    assert [row["record"]["id"] for row in rows(tmp_path / "batch")] == list(range(121))


@pytest.mark.asyncio
async def test_killed_batch_resumes_generic_children_with_exact_provenance(api, tmp_path):
    base, state = api
    manifest = BatchManifest(
        partitions=[
            {"recipe": {"url": base + "/pause?offset=0&limit=200&category=a"}},
            {"recipe": {"url": base + "/offset?offset=0&limit=200&category=b"}},
        ],
        identity_paths=["/id"],
    )
    source = tmp_path / "manifest.json"
    source.write_text(manifest.model_dump_json())
    options = tmp_path / "options.json"
    options.write_text('{"allow_private":true,"delay":0}')
    output = tmp_path / "batch"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "magic_scraper",
        "harvest-batch",
        str(source),
        "--collection-options",
        str(options),
        "--out",
        str(output),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        assert await asyncio.to_thread(state["entered"].wait, 15)
        process.kill()
        await process.wait()
    finally:
        state["release"].set()
        if process.returncode is None:
            process.kill()
            await process.wait()
    with sqlite3.connect(output / "jobs" / manifest.partitions[0].id / "job.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM records").fetchone()[0] == 200
    result = await harvest_batch(request(manifest), output)
    assert result["status"] == "complete" and result["overlap"]["rows"] == 5014
    data = rows(output)
    assert {(r["record"]["id"], r["record"]["category"]) for r in data} == {
        (i, category) for i in range(2507) for category in ("a", "b")
    }
    assert result["overlap"]["conflicting_identity_groups"] == 2507
    assert result["overlap"]["cross_partition_identity_groups"] == 2507


@pytest.mark.asyncio
async def test_shared_request_budget_bounds_actual_http_calls(api, tmp_path):
    base, state = api
    state["total"] = 121
    manifest = BatchManifest(
        partitions=[
            {"recipe": {"url": base + "/offset?offset=0&limit=40&category=a"}},
            {"recipe": {"url": base + "/offset?offset=0&limit=40&category=b"}},
        ],
        identity_paths=["/id"],
        comparison_paths=["/id", "/name"],
    )
    output = tmp_path / "batch"
    result = await harvest_batch(request(manifest, max_requests=3), output)
    assert result["status"] == "partial"
    assert result["metrics"]["requests"] <= 3 and len(state["hits"]) <= 3
    assert not any("category=b" in hit for hit in state["hits"])
    result = await harvest_batch(request(manifest), output)
    assert result["status"] == "complete" and result["overlap"]["rows"] == 242
    assert result["overlap"]["conflicting_identity_groups"] == 0
    assert result["overlap"]["cross_partition_content_groups"] == 121


@pytest.mark.asyncio
async def test_batch_binds_profile_identity_and_preserves_credentials(tableau_site, tmp_path):
    from magic_scraper.sessions import PrepareSessionRequest, prepare_session

    base, state = tableau_site
    small(state)
    manifest = await plan(base, tmp_path / "inspect")
    profiles = tmp_path / "profiles"
    state["auth"] = True
    for name in ("one", "two"):
        prepared = await prepare_session(
            PrepareSessionRequest(
                url=base + "/prepare",
                access_profile=name,
                profiles_dir=str(profiles),
                browser="chromium",
                allow_private=True,
                delay=0,
                ready_selector="#ready",
            )
        )
        assert prepared["status"] == "prepared"
    output = tmp_path / "batch"
    options = {"access_profile": "one", "profiles_dir": str(profiles)}
    first = await harvest_batch(request(manifest, collection=options, max_partitions_per_run=1), output)
    assert first["completed_partitions"] == 1
    with pytest.raises(ValueError, match="access identity changed"):
        await harvest_batch(request(manifest, collection={**options, "access_profile": "two"}), output)
    final = await harvest_batch(request(manifest, collection=options), output)
    assert final["status"] == "complete" and final["overlap"]["rows"] == 121
    assert "tableau_fixture_auth" not in json.dumps([first, final])


@pytest.mark.asyncio
async def test_combined_export_limit_is_explicit_and_locally_recoverable(tableau_site, tmp_path):
    base, state = tableau_site
    small(state)
    manifest = await plan(base, tmp_path / "inspect")
    out = tmp_path / "batch"
    complete = await harvest_batch(request(manifest), out)
    size = complete["artifacts"]["dataset"]["bytes"]
    partial = await harvest_batch(request(manifest, max_output_bytes=size - 1), out)
    assert partial["status"] == "partial" and partial["artifacts"]["dataset"]["truncated"]
    assert partial["metrics"]["requests"] == 0
    final = await harvest_batch(request(manifest), out)
    assert (
        final["status"] == "complete"
        and final["artifacts"]["dataset"]["sha256"] == complete["artifacts"]["dataset"]["sha256"]
    )
