"""Exact dataset contracts using files, SQLite checkpoints, real collectors and processes."""

import asyncio
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest
from filelock import FileLock

from test_harvest import api as api
from test_tableau import tableau_site as tableau_site
from magic_scraper.batch import harvest_batch
from magic_scraper.batch_spec import BatchManifest, BatchPartition, BatchRequest
from magic_scraper.harvest import HarvestRequest, harvest
from magic_scraper.reconcile import ReconcileRequest, ReconcileStore, reconcile
from magic_scraper.recipes import CollectionRecipe


def write(path, rows):
    with path.open("w") as stream:
        for row in rows:
            stream.write(json.dumps(row) + "\n")
    return str(path)


def request(tmp, left, right, **options):
    return ReconcileRequest(
        reference={"path": write(tmp / "left.jsonl", left)},
        candidate={"path": write(tmp / "right.jsonl", right)},
        require_complete_sources=False,
        **options,
    )


def rows(result, artifact):
    return [json.loads(line) for line in Path(result["artifacts"][artifact]["path"]).read_text().splitlines()]


def test_reordering_multiplicity_resume_and_exact_identity_counts(tmp_path):
    expected = [{"id": i, "value": i % 7} for i in range(2317)]
    expected += [expected[4], expected[4]]
    req = request(tmp_path, expected, reversed(expected), identity_paths=["/id"], max_rows_per_run=107)
    out = tmp_path / "compare"
    first = reconcile(req, out)
    assert first["status"] == "partial" and first["metrics"]["indexed_rows_this_run"] == 107
    assert first["progress"][0]["indexed_rows"] == 107 and not first["accepted"]
    final = reconcile(req.model_copy(update={"max_rows_per_run": 10000}), out)
    assert final["accepted"] and final["summary"]["matching_occurrences"] == 2319
    ids = final["summary"]["identities"]
    assert (
        ids["shared"] == 2317 and ids["duplicate_reference_groups"] == ids["duplicate_candidate_groups"] == 1
    )
    assert ids["shared_with_different_occurrences"] == 0
    assert not rows(final, "occurrence-differences.jsonl")
    assert rows(final, "identity-differences.jsonl")[0]["reference_occurrences"] == 3
    saved = {
        n: Path(final["artifacts"][n]["path"]).read_bytes()
        for n in ("occurrence-differences.jsonl", "identity-differences.jsonl", "field-differences.jsonl")
    }
    reused = reconcile(req, out)
    assert (
        reused["accepted"]
        and reused["metrics"]["indexed_rows_this_run"] == reused["metrics"]["requests"] == 0
    )
    assert all(Path(reused["artifacts"][n]["path"]).read_bytes() == content for n, content in saved.items())


def test_equal_count_with_replaced_id_and_changed_fields_fails(tmp_path):
    req = request(
        tmp_path,
        [{"id": 1, "x": "a"}, {"id": 2, "x": None}, {"id": 3, "x": 1}],
        [{"id": 1, "x": "b"}, {"id": 2}, {"id": 4, "x": 1}],
        identity_paths=["/id"],
    )
    result = reconcile(req, tmp_path / "compare")
    assert result["status"] == "complete" and not result["accepted"]
    assert result["summary"]["matching_occurrences"] == 0
    ids = result["summary"]["identities"]
    assert (
        ids["reference_only"] == ids["candidate_only"] == 1 and ids["shared_with_different_occurrences"] == 2
    )
    diff = {tuple(r["identity"]): r for r in rows(result, "field-differences.jsonl")}
    assert diff[(1,)]["reference"] == {"present": True, "value": "a"}
    assert diff[(2,)]["reference"] == {"present": True, "value": None} and diff[(2,)]["candidate"] == {
        "present": False
    }


def test_duplicate_identity_variants_are_not_arbitrarily_paired(tmp_path):
    req = request(
        tmp_path,
        [{"id": 1, "x": 1}, {"id": 1, "x": 2}, {"id": 2, "x": 3}],
        [{"id": 1, "x": 1}, {"id": 1, "x": 9}, {"id": 2, "x": 3}],
        identity_paths=["/id"],
    )
    result = reconcile(req, tmp_path / "compare")
    assert not result["accepted"] and result["summary"]["matching_occurrences"] == 2
    assert result["summary"]["identities"]["conflicting_reference_groups"] == 1
    assert result["summary"]["identities"]["conflicting_candidate_groups"] == 1
    assert rows(result, "field-differences.jsonl") == []
    assert len(rows(result, "identity-differences.jsonl")) == 3


@pytest.mark.parametrize("value", [None, "", " ", [], {}, ["id"]])
def test_missing_or_invalid_requested_identity_never_passes(tmp_path, value):
    req = request(tmp_path, [{"id": value}], [{"id": value}], identity_paths=["/id"])
    result = reconcile(req, tmp_path / "compare")
    assert not result["accepted"] and result["summary"]["matching_occurrences"] == 1
    assert result["summary"]["identities"]["missing_reference_rows"] == 1


def test_unique_identity_gate_and_explicit_superset_relation(tmp_path):
    left = [{"id": 1, "x": 1}, {"id": 1, "x": 1}]
    req = request(tmp_path, left, left, identity_paths=["/id"], require_unique_identities=True)
    result = reconcile(req, tmp_path / "unique")
    assert not result["accepted"] and not result["checks"]["identity_uniqueness"]
    req = request(
        tmp_path, [{"id": 1}], [{"id": 1}, {"id": 2}], identity_paths=["/id"], relation="contains_reference"
    )
    result = reconcile(req, tmp_path / "superset")
    assert result["accepted"] and result["summary"]["candidate_only_occurrences"] == 1


def test_projection_maps_different_api_shapes_and_preserves_types(tmp_path):
    left = write(tmp_path / "a.jsonl", [{"data": {"identifier": 1, "price": 10.0}}])
    right = write(tmp_path / "b.jsonl", [{"sku": 1, "cost": 10.0}])
    req = ReconcileRequest(
        reference={"path": left, "record_path": "/data", "fields": {"id": "/identifier", "value": "/price"}},
        candidate={"path": right, "fields": {"id": "/sku", "value": "/cost"}},
        identity_paths=["/id"],
        require_complete_sources=False,
    )
    assert reconcile(req, tmp_path / "mapped")["accepted"]
    write(Path(right), [{"sku": 1, "cost": 10}])
    result = reconcile(req, tmp_path / "typed")
    assert not result["accepted"]
    assert rows(result, "field-differences.jsonl")[0]["path"] == "/value"


def test_raw_source_completion_is_not_invented(tmp_path):
    req = request(tmp_path, [{"id": 1}], [{"id": 1}]).model_copy(update={"require_complete_sources": True})
    result = reconcile(req, tmp_path / "compare")
    assert result["summary"]["matching_occurrences"] == 1 and not result["accepted"]
    assert not result["checks"]["source_completion"]


def test_projection_missing_field_and_amplification_are_bounded(tmp_path):
    req = request(tmp_path, [{"x": "a" * 500}], [{"x": "a" * 500}], max_record_bytes=1000)
    missing = req.model_dump()
    missing["reference"]["fields"] = {"id": "/unknown"}
    assert (
        "projection field is missing"
        in reconcile(ReconcileRequest.model_validate(missing), tmp_path / "missing")["reason"]
    )
    huge = req.model_dump()
    huge["reference"]["fields"] = {str(i): "/x" for i in range(10)}
    assert (
        "Projected record exceeds"
        in reconcile(ReconcileRequest.model_validate(huge), tmp_path / "huge")["reason"]
    )


def test_changed_unread_suffix_same_size_and_mtime_stops_generation(tmp_path):
    req = request(
        tmp_path, [{"id": i} for i in range(20)], [{"id": i} for i in range(20)], max_rows_per_run=1
    )
    out = tmp_path / "compare"
    assert reconcile(req, out)["status"] == "partial"
    file = tmp_path / "right.jsonl"
    stat = file.stat()
    raw = file.read_bytes().replace(b"19", b"99")
    file.write_bytes(raw)
    os.utime(file, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    result = reconcile(req, out)
    assert result["phase"] == "source_changed" and not result["accepted"]
    assert Path(result["artifacts"]["source_change"]).is_file()
    assert reconcile(req, out)["metrics"]["indexed_rows_this_run"] == 0


@pytest.mark.parametrize("damage", ["body", "cursor", "row", "identity", "marker"])
def test_index_corruption_rejected(tmp_path, damage):
    req = request(tmp_path, [{"id": 1}], [{"id": 1}], identity_paths=["/id"])
    out = tmp_path / "compare"
    assert reconcile(req, out)["accepted"]
    with sqlite3.connect(out / "reconcile.sqlite3") as db:
        db.execute(
            {
                "body": "UPDATE payloads SET body='{}'",
                "cursor": "UPDATE inputs SET rows=2 WHERE side=0",
                "row": "UPDATE records SET provenance='{}' WHERE side=0",
                "identity": "UPDATE identities SET body='[99]'",
                "marker": "UPDATE inputs SET complete=0 WHERE side=0",
            }[damage]
        )
    result = reconcile(req, out)
    assert result["status"] == "failed" and not result["accepted"]


def test_transaction_failure_does_not_advance_input_cursor(tmp_path):
    req = request(tmp_path, [{"id": i} for i in range(4)], [{"id": i} for i in range(4)])
    out = tmp_path / "compare"
    out.mkdir()
    store = ReconcileStore(out, req)
    store.db.execute(
        "CREATE TRIGGER fail_record BEFORE INSERT ON records WHEN NEW.ordinal=3 BEGIN SELECT RAISE(ABORT,'injected'); END"
    )
    store.db.commit()
    store.db.close()
    failed = reconcile(req, out)
    assert failed["status"] == "failed" and failed["metrics"]["indexed_rows_this_run"] == 0
    with sqlite3.connect(out / "reconcile.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM records").fetchone()[0] == 0
        assert db.execute("SELECT sum(rows) FROM inputs").fetchone()[0] == 0
        db.execute("DROP TRIGGER fail_record")
    assert reconcile(req, out)["accepted"]


def test_output_and_index_budgets_resume_without_losing_differences(tmp_path):
    req = request(
        tmp_path,
        [{"id": i, "x": 1} for i in range(20)],
        [{"id": i, "x": 2} for i in range(20)],
        identity_paths=["/id"],
        max_projected_bytes=20,
    )
    out = tmp_path / "compare"
    partial = reconcile(req, out)
    assert partial["status"] == "partial" and partial["metrics"]["indexed_rows_this_run"] == 1
    result = reconcile(req.model_copy(update={"max_projected_bytes": 10000, "max_output_bytes": 1}), out)
    assert result["status"] == "partial" and result["reason"] == "detail_output_budget"
    assert result["artifacts"]["occurrence-differences.jsonl"]["total_rows"] == 40
    final = reconcile(req.model_copy(update={"max_projected_bytes": 10000, "max_output_bytes": 100000}), out)
    assert final["status"] == "complete" and not final["accepted"]
    assert (
        len(rows(final, "field-differences.jsonl")) == 20 and final["metrics"]["indexed_rows_this_run"] == 0
    )


@pytest.mark.parametrize("content", [b'{"x":1,"x":2}\n', b'{"x":NaN}\n', b"\n", b'{"broken"\n'])
def test_malformed_or_ambiguous_jsonl_is_rejected(tmp_path, content):
    req = request(tmp_path, [], [])
    Path(req.reference.path).write_bytes(content)
    assert reconcile(req, tmp_path / "compare")["status"] == "failed"


def test_empty_files_nested_pointer_paths_and_expected_hash(tmp_path):
    req = request(tmp_path, [], [], identity_paths=["/id"])
    assert reconcile(req, tmp_path / "empty")["accepted"]
    req = request(
        tmp_path,
        [{"id": 1, "a/b": {"~x": [1, None]}}],
        [{"id": 1, "a/b": {"~x": [1]}}],
        identity_paths=["/id"],
    )
    result = reconcile(req, tmp_path / "nested")
    assert rows(result, "field-differences.jsonl")[0]["path"] == "/a~1b/~0x/1"
    changed = req.model_dump()
    changed["reference"]["expected_sha256"] = "0" * 64
    assert (
        "expected_sha256" in reconcile(ReconcileRequest.model_validate(changed), tmp_path / "hash")["reason"]
    )


def test_locks_symlinks_and_output_overlap_preserve_inputs(tmp_path):
    req = request(tmp_path, [{"id": 1}], [{"id": 1}])
    out = tmp_path / "compare"
    out.mkdir()
    with FileLock(out / "reconcile.lock"):
        assert reconcile(req, out)["status"] == "busy"
    (out / "reconcile.sqlite3").symlink_to(tmp_path / "unrelated")
    assert reconcile(req, out)["status"] == "failed" and not (tmp_path / "unrelated").exists()
    before = Path(req.reference.path).read_bytes()
    with pytest.raises(ValueError, match="separate|contain"):
        reconcile(req, tmp_path)
    assert Path(req.reference.path).read_bytes() == before


@pytest.mark.asyncio
async def test_real_tableau_parent_batch_vs_filtered_children(tableau_site, tmp_path):
    base, state = tableau_site
    state["db"].execute("DELETE FROM data WHERE ordinal>=121")
    state["db"].commit()
    recipe = CollectionRecipe(url=base + "/views/Fixture/View")
    options = {"allow_private": True, "browser": "chromium", "delay": 0}
    ref = await harvest(HarvestRequest(recipe=recipe, **options), tmp_path / "parent")
    assert ref["status"] == "complete" and ref["records"] == 121
    plan = BatchManifest(
        partitions=[
            BatchPartition(
                recipe=CollectionRecipe(
                    url=recipe.url, tableau={"filters": [{"field": "Category", "values": [v]}]}
                )
            )
            for v in ("even", "odd")
        ]
    )
    batch = await harvest_batch(BatchRequest(manifest=plan, collection=options), tmp_path / "children")
    assert batch["status"] == "complete"
    req = ReconcileRequest(
        reference={"path": str(tmp_path / "parent")},
        candidate={"path": str(tmp_path / "children")},
        identity_paths=["/Name"],
        require_unique_identities=True,
    )
    result = reconcile(req, tmp_path / "compare")
    assert result["accepted"] and result["summary"]["matching_occurrences"] == 121
    assert result["inputs"][0]["evidence"]["adapter"] == "tableau"
    assert result["inputs"][1]["evidence"]["completion"] == "complete"
    with FileLock(tmp_path / "parent/job.lock"):
        assert reconcile(req, tmp_path / "compare")["status"] == "busy"
    # Corrupt the backing checkpoint while leaving the exported file untouched.
    with sqlite3.connect(tmp_path / "parent/job.sqlite3") as db:
        db.execute("UPDATE records SET body='{}' WHERE ordinal=1")
    assert reconcile(req, tmp_path / "compare")["status"] == "failed"


@pytest.mark.asyncio
async def test_partial_managed_sources_do_not_pass_and_growth_needs_new_generation(api, tmp_path):
    base, state = api
    state["total"] = 311
    recipe = CollectionRecipe(url=base + "/offset?offset=0&limit=100&category=a", page_size=100)
    options = {"allow_private": True, "respect_robots": False, "delay": 0}
    partial = await harvest(HarvestRequest(recipe=recipe, max_pages=1, **options), tmp_path / "job")
    assert partial["status"] == "partial" and partial["records"] == 100
    req = ReconcileRequest(
        reference={"path": str(tmp_path / "job")},
        candidate={"path": str(tmp_path / "job")},
        identity_paths=["/id"],
    )
    result = reconcile(req, tmp_path / "partial")
    assert (
        result["status"] == "complete"
        and not result["accepted"]
        and not result["checks"]["source_completion"]
    )
    complete = await harvest(HarvestRequest(recipe=recipe, **options), tmp_path / "job")
    assert complete["status"] == "complete" and complete["records"] == 311
    changed = reconcile(req, tmp_path / "partial")
    assert changed["phase"] == "source_changed" and not changed["accepted"]
    final = reconcile(req, tmp_path / "finished")
    assert final["accepted"] and final["summary"]["matching_occurrences"] == 311


def test_contract_changes_do_not_overwrite_previous_certificates(tmp_path):
    req = request(tmp_path, [{"id": 1}], [{"id": 1}])
    out = tmp_path / "compare"
    assert reconcile(req, out)["accepted"]
    previous = (out / "reconciliation.json").read_bytes()
    other = req.model_copy(update={"identity_paths": ["/id"]})
    assert reconcile(other, out)["status"] == "failed"
    assert (out / "reconciliation.json").read_bytes() == previous


@pytest.mark.asyncio
async def test_managed_export_corruption_and_reconciliation_marker_fail(api, tmp_path):
    base, state = api
    state["total"] = 3
    recipe = CollectionRecipe(url=base + "/offset")
    await harvest(
        HarvestRequest(recipe=recipe, allow_private=True, respect_robots=False, delay=0), tmp_path / "job"
    )
    req = ReconcileRequest(
        reference={"path": str(tmp_path / "job")}, candidate={"path": str(tmp_path / "job")}
    )
    exported = tmp_path / "job/records.jsonl"
    original = exported.read_bytes()
    exported.write_bytes(original.replace(b"row-1", b"row-9"))
    result = reconcile(req, tmp_path / "corrupt")
    assert result["status"] == "failed" and "checkpoint body" in result["reason"]
    exported.write_bytes(original)
    with sqlite3.connect(tmp_path / "job/job.sqlite3") as db:
        db.execute(
            "INSERT INTO meta VALUES (?,?)", ("tableau", json.dumps({"phase": "rows", "reconciled": False}))
        )
    result = reconcile(req, tmp_path / "marker")
    assert result["status"] == "failed" and "reconciliation marker" in result["reason"]


@pytest.mark.asyncio
async def test_cli_killed_mid_index_resumes_exact_large_files(tmp_path):
    req = request(
        tmp_path,
        ({"id": i, "v": i % 11} for i in range(20000)),
        ({"id": i, "v": i % 11} for i in reversed(range(20000))),
        identity_paths=["/id"],
    )
    spec = tmp_path / "spec.json"
    spec.write_text(req.model_dump_json())
    out = tmp_path / "compare"
    command = [sys.executable, "-m", "magic_scraper", "reconcile", "--spec", str(spec), "--out", str(out)]
    proc = await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    checkpoint = out / "reconcile.sqlite3"
    observed = False
    try:
        for _ in range(2000):
            if proc.returncode is not None:
                break
            if checkpoint.exists():
                try:
                    with sqlite3.connect(checkpoint.as_uri() + "?mode=ro", uri=True) as db:
                        # The schema can exist before the initial input rows commit.
                        observed = db.execute("SELECT coalesce(sum(rows),0) FROM inputs").fetchone()[0] >= 1000
                except sqlite3.Error:
                    pass
                if observed:
                    break
            await asyncio.sleep(0.01)
        assert observed, "No committed index chunk before process completion"
        proc.kill()
        await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.communicate()
    result = reconcile(req, out)
    assert result["accepted"] and result["summary"]["matching_occurrences"] == 20000
    assert result["summary"]["identities"]["shared"] == 20000
    final = await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    stdout, stderr = await final.communicate()
    assert final.returncode == 0, stderr.decode()
    assert json.loads(stdout)["accepted"] and json.loads(stdout)["metrics"]["indexed_rows_this_run"] == 0
