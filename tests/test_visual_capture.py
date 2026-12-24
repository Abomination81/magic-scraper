"""Pixel-only state discovery, preserved evidence and local inference behavior."""

import hashlib
import base64
import json
import os
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from magic_scraper.explore import ExploreRequest, explore

HTML = (Path(__file__).parent / "fixtures/canvas-records.html").read_text()


@pytest.fixture
def canvas_site():
    hits = Counter()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            hits[self.path] += 1
            body = HTML
            media = "text/html"
            if self.path == "/tainted":
                body = (
                    """<canvas width="850" height="250"></canvas><p id="status"></p><script>
                const image=new Image();image.src='http://localhost:%s/pixels';image.onload=()=>{
                  const canvas=document.querySelector('canvas');canvas.getContext('2d').drawImage(image,0,0);
                  try{canvas.toDataURL();document.querySelector('#status').textContent='readable';}
                  catch(error){document.querySelector('#status').textContent=error.name;}
                };</script>"""
                    % self.server.server_port
                )
            if self.path == "/popup":
                body = "<button id=\"open\" onclick=\"window.open('/canvas','canvas-child');this.disabled=true\">Open records</button>"
            if self.path == "/frame":
                body = '<iframe src="/canvas" style="width:1000px;height:400px"></iframe>'
            if self.path == "/hidden":
                body = HTML.replace("<canvas id=", "<canvas hidden id=")
            if self.path == "/outside":
                body = HTML.replace("<canvas id=", '<canvas style="position:absolute;top:1200px" id=')
            if self.path == "/shadow":
                body = HTML.replace(
                    '<canvas id="records" width="850" height="250"></canvas>', '<div id="host"></div>'
                )
                body = body.replace(
                    "const images =",
                    'const root=document.querySelector("#host").attachShadow({mode:"open"});root.innerHTML=\'<canvas id="records" width="850" height="250"></canvas>\'; const images =',
                )
                body = body.replace("document.querySelector('canvas')", "root.querySelector('canvas')")
            raw = body.encode()
            if self.path == "/pixels":
                images = json.loads(HTML.split("const images = ", 1)[1].split("; let current", 1)[0])
                raw, media = base64.b64decode(images[0]), "image/png"
            self.send_response(200)
            self.send_header("Content-Type", media)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", hits
    server.shutdown()
    server.server_close()
    thread.join()


def request(url, **kwargs):
    values = dict(
        url=url,
        browser="chromium",
        allow_private=True,
        respect_robots=False,
        static_discovery=False,
        delay=0,
        timeout=3,
        settle_ms=100,
        settle_timeout=1,
        max_seconds=60,
        max_actions=15,
        max_states=8,
        max_action_depth=4,
        visual_capture={},
    )
    values.update(kwargs)
    return ExploreRequest(**values)


def assets(result):
    return [
        json.loads(line)
        for line in Path(result["artifacts"]["visual_manifest"]["path"]).read_text().splitlines()
    ]


async def test_canvas_state_changes_and_completed_offline_reuse(canvas_site, tmp_path, monkeypatch):
    base, hits = canvas_site
    req = request(base + "/canvas")
    result, report = await explore(req, tmp_path)
    assert result["ui_states"] == 3, report["ui"]["deferred"]
    images = assets(result)
    assert len(images) == 3
    assert len({image["pixel_sha256"] for image in images}) == 3
    assert len({item["state_id"] for image in images for item in image["observations"]}) == 3
    assert all(image["width"] == 850 and image["height"] == 250 for image in images)
    assert any(len(state["path"]) == 2 for state in report["ui"]["states"])
    original = dict(hits)
    from magic_scraper.browser_runtime import BrowserRuntime

    async def forbidden(*args, **kwargs):
        pytest.fail("Completed reuse must not enter browser or OCR")

    monkeypatch.setattr(BrowserRuntime, "__aenter__", forbidden)
    monkeypatch.setattr("magic_scraper.visual_capture.recognize", forbidden)
    replay, _ = await explore(req, tmp_path)
    assert dict(hits) == original and replay["ui_branches_this_run"] == 0
    assert assets(replay) == images


@pytest.mark.parametrize("route", ["/frame", "/shadow"])
async def test_frame_and_shadow_pixel_states(canvas_site, tmp_path, route):
    result, report = await explore(request(canvas_site[0] + route), tmp_path)
    assert result["ui_states"] == 3, report["ui"]["deferred"]
    assert len(assets(result)) == 3
    if route == "/frame":
        assert all(item["frame_path"] for image in assets(result) for item in image["observations"])
    else:
        assert all(
            "#host >>" in item["selector"] for image in assets(result) for item in image["observations"]
        )


@pytest.mark.parametrize(
    "policy,reason",
    [
        ({"max_image_pixels": 1000}, "visual_image_pixel_budget"),
        ({"max_image_bytes": 100}, "visual_image_byte_budget"),
        ({"max_total_bytes": 100}, "visual_total_byte_budget"),
        ({"max_images": 1}, "visual_image_count_budget"),
    ],
)
async def test_capture_bounds_are_explicit(canvas_site, tmp_path, policy, reason):
    result, report = await explore(request(canvas_site[0] + "/canvas", visual_capture=policy), tmp_path)
    assert any(item["reason"] == reason for item in report["ui"]["deferred"])
    assert len(assets(result)) <= policy.get("max_images", 0)


@pytest.mark.parametrize("route", ["/hidden", "/outside"])
async def test_unseen_canvas_is_not_fabricated(canvas_site, tmp_path, route):
    result, report = await explore(request(canvas_site[0] + route, max_action_depth=0), tmp_path)
    assert not assets(result)
    if route == "/outside":
        assert any(
            item.get("reason") == "visual_canvas_outside_viewport"
            for state in report["ui"]["states"]
            for frame in state["frames"]
            for item in frame["visual"]
        )


@pytest.mark.parametrize("damage", ["changed", "missing", "symlink"])
async def test_saved_pixel_damage_rejected_before_network(canvas_site, tmp_path, damage):
    req = request(canvas_site[0] + "/canvas", max_action_depth=0)
    result, _ = await explore(req, tmp_path)
    path = Path(assets(result)[0]["file"]["path"])
    before = dict(canvas_site[1])
    if damage == "changed":
        path.write_bytes(b"changed")
    elif damage == "missing":
        path.unlink()
    else:
        dest = tmp_path / "target.png"
        path.rename(dest)
        path.symlink_to(dest)
    with pytest.raises(ValueError):
        await explore(req, tmp_path)
    assert dict(canvas_site[1]) == before


def ocr_models():
    root = os.environ.get("MAGIC_TEST_VISUAL_MODELS")
    if not root:
        pytest.skip("Local visual OCR models not configured")
    result = {}
    for name, filename in [
        ("detection", "PP-OCRv6_det_small.onnx"),
        ("recognition", "PP-OCRv6_rec_small.onnx"),
    ]:
        path = Path(root) / filename
        result[name] = {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    return result


async def test_real_ocr_owned_cells_and_model_free_replay(canvas_site, tmp_path, monkeypatch):
    options = ocr_models()
    req = request(canvas_site[0] + "/canvas", visual_capture={"ocr": options})
    result, report = await explore(req, tmp_path)
    images = assets(result)
    assert len(images) == 3, report["ui"]["deferred"]
    texts = {region["text"] for image in images for region in image["ocr"]["regions"]}
    expected = {
        "A101",
        "North",
        "1250.50",
        "A102",
        "South",
        "900.25",
        "A103",
        "West",
        "735.00",
        "A104",
        "East",
        "618.75",
        "A105",
        "Central",
        "410.10",
        "A106",
        "Coastal",
        "302.90",
    }
    assert expected <= texts, texts
    assert all(
        image["ocr"]["status"] == "observed" and not image["ocr"]["structure_verified"] for image in images
    )

    async def forbidden(*args, **kwargs):
        pytest.fail("Completed replay must not invoke OCR")

    monkeypatch.setattr("magic_scraper.visual_capture.recognize", forbidden)
    before = dict(canvas_site[1])
    replay, _ = await explore(req, tmp_path)
    assert dict(canvas_site[1]) == before and assets(replay) == images


async def test_missing_model_retains_original_pixels(canvas_site, tmp_path):
    model = {"path": str(tmp_path / "missing.onnx"), "sha256": "0" * 64}
    result, report = await explore(
        request(
            canvas_site[0] + "/canvas",
            max_action_depth=0,
            visual_capture={"ocr": {"detection": model, "recognition": model}},
        ),
        tmp_path,
    )
    image = assets(result)[0]
    assert Path(image["file"]["path"]).is_file()
    assert image["ocr"]["reason"] == "visual_ocr_model_missing"
    assert any(item["reason"] == "visual_ocr_incomplete" for item in report["ui"]["deferred"])
    assert report["coverage"]["capture_incomplete"]


def test_explicit_non_rendering_engine_rejected_and_default_identity_preserved():
    with pytest.raises(ValueError, match="pixel rendering"):
        request("https://example.test", browser="obscura")
    assert "visual_capture" not in ExploreRequest(url="https://example.test").model_dump()


async def test_acquisition_pins_pixels_and_manifest_for_zero_request_reuse(canvas_site, tmp_path):
    from magic_scraper.acquisition import acquire_site
    from magic_scraper.acquisition_spec import AcquisitionRequest
    from magic_scraper.frontier_spec import FrontierRequest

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
        browser_jobs=[request(url)],
        collect_apis=False,
        download_files=False,
    )
    result = await acquire_site(req, tmp_path)
    jobs = [json.loads(line) for line in (tmp_path / "jobs.jsonl").read_text().splitlines()]
    job = next(job for job in jobs if job["kind"] == "browser")
    pinned = {k: v for k, v in job["artifacts"].items() if k.startswith("visual_")}
    assert len(pinned) == 4, job
    assert all(Path(value["path"]).is_file() for value in pinned.values())
    assert result["pipeline_exhausted"], result
    before = dict(canvas_site[1])
    replay = await acquire_site(req, tmp_path)
    assert replay["requests_this_run"] == replay["stages_this_run"] == 0
    assert dict(canvas_site[1]) == before


async def test_incremental_visual_frontier_resume(canvas_site, tmp_path):
    req = request(canvas_site[0] + "/canvas", max_branches_per_run=1)
    first, _ = await explore(req, tmp_path)
    assert first["ui_pending_branches"]
    first_pixels = {image["id"] for image in assets(first)}
    for _ in range(5):
        result, report = await explore(req, tmp_path)
        if result["ui_frontier_status"] == "exhausted":
            break
    assert result["ui_frontier_status"] == "exhausted", report["ui"]["deferred"]
    assert result["ui_states"] == 3 and len(assets(result)) == 3
    assert first_pixels <= {image["id"] for image in assets(result)}


async def test_tampered_model_hash_never_replaces_pixel_evidence(canvas_site, tmp_path):
    model_path = tmp_path / "local-model.onnx"
    model_path.write_bytes(b"untrusted model bytes")
    model = {"path": str(model_path), "sha256": "0" * 64}
    result, _ = await explore(
        request(
            canvas_site[0] + "/canvas",
            max_action_depth=0,
            visual_capture={"ocr": {"detection": model, "recognition": model}},
        ),
        tmp_path / "capture",
    )
    image = assets(result)[0]
    assert image["ocr"]["reason"] == "visual_ocr_model_hash_mismatch"
    assert image["file"]["sha256"] == hashlib.sha256(Path(image["file"]["path"]).read_bytes()).hexdigest()


async def test_ocr_region_budget_preserves_pixels_and_reports_partial(canvas_site, tmp_path):
    options = {**ocr_models(), "max_regions": 2}
    result, report = await explore(
        request(canvas_site[0] + "/canvas", max_action_depth=0, visual_capture={"ocr": options}), tmp_path
    )
    image = assets(result)[0]
    assert image["ocr"]["status"] == "partial" and image["ocr"]["truncated"]
    assert len(image["ocr"]["regions"]) == 2
    assert report["coverage"]["capture_incomplete"]


async def test_ocr_timeout_preserves_pixels(canvas_site, tmp_path):
    options = {**ocr_models(), "max_seconds": 0.1}
    result, report = await explore(
        request(canvas_site[0] + "/canvas", max_action_depth=0, visual_capture={"ocr": options}), tmp_path
    )
    image = assets(result)[0]
    assert image["ocr"]["reason"] == "visual_ocr_time_budget"
    assert Path(image["file"]["path"]).is_file()
    assert report["coverage"]["capture_incomplete"]


async def test_tainted_canvas_uses_rendered_pixels(canvas_site, tmp_path):
    req = request(
        canvas_site[0] + "/tainted",
        allowed_hosts=["localhost:" + canvas_site[0].rsplit(":", 1)[1]],
        max_action_depth=0,
    )
    result, report = await explore(req, tmp_path)
    assert canvas_site[1]["/pixels"] == 1
    assert any(
        "SecurityError" in frame["visible_text"]
        for state in report["ui"]["states"]
        for frame in state["frames"]
    )
    assert len(assets(result)) == 1, report["ui"]["deferred"]
    image = assets(result)[0]
    assert image["width"] == 850 and image["height"] == 250
    assert not report["coverage"]["capture_incomplete"]


async def test_popup_visual_state_and_target_lineage(canvas_site, tmp_path):
    result, report = await explore(request(canvas_site[0] + "/popup", discover_popups=True), tmp_path)
    assert len(assets(result)) == 3, report["ui"]["deferred"]
    observations = [item for image in assets(result) for item in image["observations"]]
    assert all(item["target_id"] and item["target_id"] != "root" for item in observations)
    assert any(len(state["path"]) >= 3 for state in report["ui"]["states"])
