import json
import sqlite3
import subprocess
import sys
from pathlib import Path
import pytest
from pydantic import BaseModel, create_model
from magic_scraper.acquisition_spec import AcquisitionRequest, semantic
from magic_scraper.acquisition_identity import contract
from magic_scraper.batch_spec import digest
from magic_scraper.recipes import canonical
from magic_scraper.acquisition import acquire_site
from browser_file_fixture import file_site as file_site


def old_contract(req, profile=None):
    return dict(codec=1, request=digest(canonical(semantic(req.model_dump()))), profile_identity=profile)


def test_numeric_default_roundtrip_and_legacy_proof():
    minimal = AcquisitionRequest(discovery={"url": "https://example.test"})
    expanded = AcquisitionRequest.model_validate(minimal.model_dump())
    assert old_contract(minimal) != old_contract(expanded)
    assert contract(minimal, None) == contract(expanded, None)
    assert contract(expanded, None, old_contract(minimal)) == contract(minimal, None, old_contract(expanded))
    for confidence in (59, 60.1, 61):
        changed = expanded.model_copy(deep=True)
        changed.documents.min_ocr_confidence = confidence
        with pytest.raises(ValueError, match="scope"):
            contract(changed, None, old_contract(minimal))
    with pytest.raises(ValueError, match="profile"):
        contract(minimal, "different", old_contract(minimal))
    with pytest.raises(ValueError, match="scope"):
        contract(minimal, None, {**old_contract(minimal), "request": "f" * 64})
    with pytest.raises(ValueError, match="scope"):
        contract(minimal, None, {**old_contract(minimal), "codec": 99})


def test_raw_json_numeric_types_and_booleans_are_not_reinterpreted():
    class RawRequest(BaseModel):
        payload: dict

    assert contract(RawRequest(payload={"x": 1}), None) != contract(RawRequest(payload={"x": 1.0}), None)
    assert contract(RawRequest(payload={"x": True}), None) != contract(RawRequest(payload={"x": 1}), None)
    assert contract(RawRequest(payload={"x": "1"}), None) != contract(RawRequest(payload={"x": 1}), None)
    many = create_model("ManyDefaults", **{f"f{i}": (float, 1) for i in range(9)})()
    with pytest.raises(ValueError, match="candidate bound"):
        contract(many, None, {**old_contract(many), "request": "f" * 64})


@pytest.mark.parametrize("bad", [[], {}, 7, "invalid"])
def test_corrupt_saved_digests_fail_explicitly(bad):
    from magic_scraper.acquisition_identity import discovery_revision

    req = AcquisitionRequest(discovery={"url": "https://example.test"})
    with pytest.raises(ValueError, match="digest corrupt"):
        contract(req, None, {**old_contract(req), "request": bad})
    with pytest.raises(ValueError, match="digest corrupt"):
        discovery_revision(req.discovery, bad)


def test_runnable_spec_preserves_inheritance_and_enforces_explicit_conflicts():
    req = AcquisitionRequest.model_validate(
        dict(
            discovery=dict(
                url="https://example.test",
                access_profile="private",
                profiles_dir="/tmp/profiles",
                allow_private=True,
                respect_robots=False,
            ),
            archive={},
            spreadsheet={},
            delimited={},
        )
    )
    with pytest.raises(ValueError, match="must match"):
        AcquisitionRequest.model_validate(req.model_dump())
    saved = req.runnable_spec()
    assert "harvest" not in saved and saved["archive"] == {}
    again = AcquisitionRequest.model_validate(saved)
    assert contract(req, "id") == contract(again, "id")
    with pytest.raises(ValueError, match="must match"):
        AcquisitionRequest.model_validate({**saved, "downloads": {"respect_robots": True}})
    with pytest.raises(ValueError, match="requires download_files"):
        AcquisitionRequest(discovery={"url": "https://example.test"}, archive={}, download_files=False)
    assert "archive" not in AcquisitionRequest(discovery={"url": "https://example.test"}).model_dump()


def test_prepare_acquisition_cli_roundtrip_without_network(tmp_path):
    req = dict(
        discovery=dict(
            url="https://example.test",
            access_profile="private",
            profiles_dir="/not/read",
            allow_private=True,
            respect_robots=False,
        ),
        archive={"nested_depth": 2},
        spreadsheet={},
    )
    spec = tmp_path / "input.json"
    out = tmp_path / "prepared.json"
    spec.write_text(json.dumps(req))
    result = subprocess.run(
        [
            str(Path(sys.executable).with_name("magic-scraper")),
            "prepare-acquisition",
            "--spec",
            str(spec),
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert json.loads(result.stdout)["network_requests"] == 0
    assert json.loads(out.read_text()) == {
        **req,
        "discovery": {**req["discovery"], "url": "https://example.test/"},
    }
    assert out.stat().st_mode & 0o777 == 0o600


async def test_existing_checkpoint_migrates_and_reuses_without_requests(file_site, tmp_path):
    base, state = file_site
    req = AcquisitionRequest.model_validate(
        dict(
            discovery=dict(
                url=base + "/http",
                allow_private=True,
                respect_robots=False,
                max_depth=1,
                conventional_documents=False,
                recover_links=False,
            ),
            harvest=dict(allow_private=True, respect_robots=False),
            downloads=dict(allow_private=True, respect_robots=False),
            export_options=dict(allow_private=True, respect_robots=False),
            follow_record_links=False,
        )
    )
    out = tmp_path / "workflow"
    result = await acquire_site(req, out)
    assert result["pipeline_exhausted"]
    old = old_contract(req)
    with sqlite3.connect(out / "acquisition.sqlite3") as db:
        db.execute("UPDATE meta SET value=? WHERE key='contract'", (canonical(old),))
    before = dict(state["hits"])
    again = await acquire_site(AcquisitionRequest.model_validate(req.model_dump()), out)
    assert (
        again["pipeline_exhausted"]
        and again["requests_this_run"] == again["stages_this_run"] == 0
        and before == dict(state["hits"])
    )
    with sqlite3.connect(out / "acquisition.sqlite3") as db:
        assert json.loads(
            db.execute("SELECT value FROM meta WHERE key='contract'").fetchone()[0]
        ) == contract(req, None)


async def test_failed_snapshot_validation_does_not_commit_migration(file_site, tmp_path):
    from pathlib import Path

    base, state = file_site
    req = AcquisitionRequest(
        discovery=dict(
            url=base + "/http",
            allow_private=True,
            respect_robots=False,
            max_depth=1,
            conventional_documents=False,
            recover_links=False,
        ),
        follow_record_links=False,
    )
    out = tmp_path / "workflow"
    assert (await acquire_site(req, out))["pipeline_exhausted"]
    old = old_contract(req)
    with sqlite3.connect(out / "acquisition.sqlite3") as db:
        db.execute("UPDATE meta SET value=? WHERE key='contract'", (canonical(old),))
        value = json.loads(db.execute("SELECT body FROM entries WHERE kind='artifact' LIMIT 1").fetchone()[0])
    Path(value["path"]).write_bytes(b"corrupt snapshot")
    before = dict(state["hits"])
    with pytest.raises(ValueError):
        await acquire_site(req, out)
    assert before == dict(state["hits"])
    with sqlite3.connect(out / "acquisition.sqlite3") as db:
        assert json.loads(db.execute("SELECT value FROM meta WHERE key='contract'").fetchone()[0]) == old
