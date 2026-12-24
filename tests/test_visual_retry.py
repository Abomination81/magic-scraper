"""Local OCR recovery must preserve acquired pixels and avoid another website visit."""

import hashlib
import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from magic_scraper.explore import explore
from test_visual_capture import assets, canvas_site as original_site, ocr_models, request


@pytest.fixture
def canvas_site():
    yield from original_site.__wrapped__()


async def test_missing_models_recover_locally_only_on_explicit_retry(canvas_site, tmp_path, monkeypatch):
    originals = ocr_models()
    options = {}
    for name, model in originals.items():
        options[name] = {**model, "path": str(tmp_path / "models" / Path(model["path"]).name)}
    req = request(canvas_site[0] + "/canvas", max_action_depth=0, visual_capture={"ocr": options})
    directory = tmp_path / "capture"
    first, report = await explore(req, directory)
    image = assets(first)[0]
    assert image["ocr"]["reason"] == "visual_ocr_model_missing"
    assert first["ui_frontier_status"] == "exhausted" and report["coverage"]["capture_incomplete"]
    pixels = {row["file"]["path"]: row["file"]["sha256"] for row in assets(first)}
    states = report["ui"]["states"]
    (tmp_path / "models").mkdir()
    for name, model in originals.items():
        shutil.copyfile(model["path"], options[name]["path"])

    async def forbidden(*args, **kwargs):
        pytest.fail("Local OCR repair must not enter browser or network")

    monkeypatch.setattr("magic_scraper.browser_runtime.BrowserRuntime.__aenter__", forbidden)
    monkeypatch.setattr("magic_scraper.transport.Transport.get", forbidden)
    hits = dict(canvas_site[1])
    unchanged, _ = await explore(req, directory)
    assert assets(unchanged)[0]["ocr"]["status"] == "failed"
    repaired, report = await explore(req.model_copy(update={"retry_failed": True}), directory)
    image = assets(repaired)[0]
    assert image["ocr"]["status"] == "observed", image["ocr"]
    assert {"A101", "North", "1250.50", "A102", "South", "900.25"} <= {
        item["text"] for item in image["ocr"]["regions"]
    }
    assert not report["coverage"]["capture_incomplete"]
    assert not any(row["reason"] == "visual_ocr_incomplete" for row in report["ui"]["deferred"])
    assert report["ui"]["states"] == states
    assert repaired["metrics"]["requests"] == repaired["ui_branches_this_run"] == 0
    assert dict(canvas_site[1]) == hits
    assert all(
        hashlib.sha256(Path(path).read_bytes()).hexdigest() == digest for path, digest in pixels.items()
    )

    monkeypatch.setattr("magic_scraper.visual_capture.recognize", forbidden)
    final, _ = await explore(req.model_copy(update={"retry_failed": True}), directory)
    assert assets(final) == assets(repaired)


@pytest.mark.parametrize("limits", [{"max_images": 1}, {"max_image_bytes": 100}])
async def test_capture_budget_preserves_pending_branch_for_larger_limits(canvas_site, tmp_path, limits):
    req = request(canvas_site[0] + "/canvas", visual_capture=limits)
    first, _ = await explore(req, tmp_path)
    assert first["ui_frontier_status"] == "partial"
    assert not first["coverage"]["whole_state_space_complete"]
    resumed, report = await explore(request(canvas_site[0] + "/canvas"), tmp_path)
    assert resumed["ui_frontier_status"] == "exhausted", report["ui"]["deferred"]
    assert resumed["ui_states"] == 3 and len(assets(resumed)) == 3
    assert not report["coverage"]["capture_incomplete"]


async def test_ocr_output_budget_can_increase_without_browser(canvas_site, tmp_path, monkeypatch):
    options = ocr_models()
    req = request(
        canvas_site[0] + "/canvas", max_action_depth=0, visual_capture={"ocr": {**options, "max_regions": 2}}
    )
    first, _ = await explore(req, tmp_path)
    assert assets(first)[0]["ocr"]["status"] == "partial"
    before = dict(canvas_site[1])

    async def forbidden(*args, **kwargs):
        pytest.fail("OCR budget expansion must reuse existing pixels")

    monkeypatch.setattr("magic_scraper.browser_runtime.BrowserRuntime.__aenter__", forbidden)
    retry = request(
        canvas_site[0] + "/canvas",
        max_action_depth=0,
        retry_failed=True,
        visual_capture={"ocr": {**options, "max_regions": 20}},
    )
    result, report = await explore(retry, tmp_path)
    assert len(assets(result)[0]["ocr"]["regions"]) == 9
    assert assets(result)[0]["ocr"]["status"] == "observed"
    assert not report["coverage"]["capture_incomplete"] and dict(canvas_site[1]) == before


async def test_failed_retry_keeps_previous_partial_observations(canvas_site, tmp_path, monkeypatch):
    req = request(
        canvas_site[0] + "/canvas",
        max_action_depth=0,
        visual_capture={"ocr": {**ocr_models(), "max_regions": 2}},
    )
    first, _ = await explore(req, tmp_path)
    original = assets(first)[0]["ocr"]

    async def failed(*args, **kwargs):
        return {"status": "failed", "reason": "visual_ocr_time_budget", "regions": []}

    monkeypatch.setattr("magic_scraper.visual_capture.recognize", failed)
    result, report = await explore(req.model_copy(update={"retry_failed": True}), tmp_path)
    image = assets(result)[0]
    assert image["ocr"] == original and image["ocr_attempts"] == 2
    assert image["ocr_last_retry_failure"]["reason"] == "visual_ocr_time_budget"
    assert report["coverage"]["capture_incomplete"]


@pytest.mark.parametrize("mutation", ["model", "score", "polygon", "truncation", "structure", "text_budget"])
async def test_resealed_invalid_ocr_evidence_fails_before_network(canvas_site, tmp_path, mutation):
    from magic_scraper.batch_spec import digest
    from magic_scraper.recipes import canonical
    from magic_scraper.ui_checkpoint import manifest

    req = request(canvas_site[0] + "/canvas", max_action_depth=0, visual_capture={"ocr": ocr_models()})
    await explore(req, tmp_path)
    before = dict(canvas_site[1])
    with sqlite3.connect(tmp_path / "ui.sqlite3") as db:
        key, raw = db.execute("SELECT key,body FROM entries WHERE kind='visual_asset'").fetchone()
        value = json.loads(raw)
        ocr = value["ocr"]
        if mutation == "model":
            ocr["models"]["detection"] = "0" * 64
        elif mutation == "score":
            ocr["regions"][0]["confidence"] = 1.5
        elif mutation == "polygon":
            ocr["regions"][0]["polygon"][0] = [1.0, 2.0, 3.0]
        elif mutation == "truncation":
            ocr["truncated"] = True
        elif mutation == "structure":
            ocr["structure_verified"] = True
        else:
            ocr["regions"][0]["text"] = "x" * (req.visual_capture.ocr.max_text_chars + 1)
        raw = canonical(value)
        db.execute(
            "UPDATE entries SET body=?,hash=?,bytes=? WHERE kind='visual_asset' AND key=?",
            (raw, digest(raw), len(raw.encode()), key),
        )
        marks = {
            (kind, key): (hash_value, size)
            for kind, key, hash_value, size in db.execute("SELECT kind,key,hash,bytes FROM entries")
        }
        db.execute("UPDATE meta SET value=? WHERE key='manifest'", (canonical(manifest(marks)),))
        db.execute(
            "UPDATE meta SET value=? WHERE key='bytes'",
            (canonical(sum(value[1] for value in marks.values())),),
        )
    with pytest.raises(ValueError):
        await explore(req, tmp_path)
    assert dict(canvas_site[1]) == before


async def test_acquisition_ocr_retry_reuses_original_snapshots(canvas_site, tmp_path, monkeypatch):
    from magic_scraper.acquisition import acquire_site
    from magic_scraper.acquisition_spec import AcquisitionRequest
    from magic_scraper.frontier_spec import FrontierRequest

    originals = ocr_models()
    options = {
        name: {**model, "path": str(tmp_path / "models" / Path(model["path"]).name)}
        for name, model in originals.items()
    }
    url = canvas_site[0] + "/canvas"
    req = AcquisitionRequest(
        discovery=FrontierRequest(
            url=url,
            respect_robots=False,
            allow_private=True,
            delay=0,
            conventional_documents=False,
            recover_links=False,
        ),
        browser_jobs=[request(url, max_action_depth=0, visual_capture={"ocr": options})],
        collect_apis=False,
        download_files=False,
    )
    out = tmp_path / "acquire"
    result = await acquire_site(req, out)
    assert not result["pipeline_exhausted"]
    jobs = [json.loads(line) for line in (out / "jobs.jsonl").read_text().splitlines()]
    job = next(job for job in jobs if job["kind"] == "browser")
    assert job["status"] == "partial"
    previous = {
        row["path"]: row["sha256"] for key, row in job["artifacts"].items() if key.startswith("visual_")
    }
    (tmp_path / "models").mkdir()
    for name, model in originals.items():
        shutil.copyfile(model["path"], options[name]["path"])
    before = dict(canvas_site[1])

    async def forbidden(*args, **kwargs):
        pytest.fail("Acquisition OCR repair must not open a browser")

    monkeypatch.setattr("magic_scraper.browser_runtime.BrowserRuntime.__aenter__", forbidden)
    result = await acquire_site(req.model_copy(update={"retry_failed": True}), out)
    assert result["pipeline_exhausted"] and result["requests_this_run"] == 0
    assert dict(canvas_site[1]) == before
    assert all(
        hashlib.sha256(Path(path).read_bytes()).hexdigest() == hashed for path, hashed in previous.items()
    )
    jobs = [json.loads(line) for line in (out / "jobs.jsonl").read_text().splitlines()]
    job = next(job for job in jobs if job["kind"] == "browser")
    rows = [
        json.loads(line)
        for line in Path(job["artifacts"]["visual_manifest"]["path"]).read_text().splitlines()
    ]
    assert rows[0]["ocr"]["status"] == "observed" and rows[0]["ocr_attempts"] == 2
