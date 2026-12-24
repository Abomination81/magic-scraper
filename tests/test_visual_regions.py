"""Non-canvas pixels alter observed states without creating inferred actions."""

import os
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from magic_scraper.explore import ExploreRequest, explore
from magic_scraper.explore_durable import stable_request
from magic_scraper.visual_spec import VisualCaptureOptions
from test_visual_capture import assets, request


@pytest.fixture
def region_site():
    root = Path(__file__).parent / "fixtures"
    bodies = {
        kind: (root / f"region-{kind}.html").read_text()
        for kind in ("image", "svg", "background", "closed-shadow")
    }
    hits = Counter()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            hits[self.path] += 1
            kind = self.path.strip("/")
            body = bodies.get(kind, bodies["image"])
            if kind == "frame":
                body = '<iframe src="/image" style="width:950px;height:350px"></iframe>'
            if kind == "two":
                body = body.replace(
                    "<button id=",
                    '<img width="30" height="30" src="data:image/svg+xml,%3Csvg xmlns="http://www.w3.org/2000/svg"/%3E"><button id=',
                )
            if kind == "hidden":
                body = body.replace('<img id="records"', '<img hidden id="records"')
            raw = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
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


@pytest.mark.parametrize(
    "route,policy,kind",
    [
        ("image", {}, "image"),
        ("svg", {}, "svg"),
        ("background", {"backgrounds": True}, "background"),
        ("closed-shadow", {"selectors": ["#records"]}, "selector"),
        ("closed-shadow", {"viewport": True}, "viewport"),
        ("frame", {}, "image"),
    ],
)
async def test_pixel_regions_discover_three_states_and_offline_reuse(
    region_site, tmp_path, monkeypatch, route, policy, kind
):
    base, hits = region_site
    req = request(base + "/" + route, visual_capture={"regions": policy})
    result, report = await explore(req, tmp_path)
    assert result["ui_states"] == 3, report["ui"]["deferred"]
    rows = assets(result)
    assert len(rows) == 3
    assert {o["kind"] for row in rows for o in row["observations"]} == {kind}
    assert len({row["pixel_sha256"] for row in rows}) == 3
    before = dict(hits)

    async def forbidden(*args, **kwargs):
        pytest.fail("Completed region replay must remain offline")

    monkeypatch.setattr("magic_scraper.browser_runtime.BrowserRuntime.__aenter__", forbidden)
    replay, _ = await explore(req, tmp_path)
    assert replay["metrics"]["requests"] == replay["ui_branches_this_run"] == 0
    assert assets(replay) == rows and dict(hits) == before


async def test_overlapping_selectors_keep_one_observation(region_site, tmp_path):
    base, _ = region_site
    result, _ = await explore(
        request(base + "/image", visual_capture={"regions": {"selectors": ["img", "#records", "img"]}}),
        tmp_path,
    )
    assert all(len(row["observations"]) == 1 for row in assets(result))


async def test_hidden_image_has_no_fabricated_capture(region_site, tmp_path):
    base, _ = region_site
    result, _ = await explore(request(base + "/hidden", visual_capture={"regions": {}}), tmp_path)
    assert not assets(result)


@pytest.mark.parametrize(
    "route,low,high,reason",
    [
        (
            "two",
            {"max_candidates_per_frame": 1},
            {"max_candidates_per_frame": 5},
            "visual_region_count_budget",
        ),
        (
            "background",
            {"backgrounds": True, "max_scan_nodes": 1},
            {"backgrounds": True, "max_scan_nodes": 100},
            "visual_region_scan_budget",
        ),
    ],
)
async def test_region_limits_keep_work_pending_and_resume(region_site, tmp_path, route, low, high, reason):
    base, _ = region_site
    first, report = await explore(request(base + "/" + route, visual_capture={"regions": low}), tmp_path)
    assert first["ui_frontier_status"] != "exhausted"
    assert any(row["reason"] == reason for row in report["ui"]["deferred"])
    resumed, report = await explore(request(base + "/" + route, visual_capture={"regions": high}), tmp_path)
    assert resumed["ui_states"] == 3, report["ui"]["deferred"]
    assert resumed["ui_frontier_status"] == "exhausted"


def test_disabled_regions_preserve_a57_serialization():
    value = VisualCaptureOptions().model_dump()
    assert "regions" not in value
    req = ExploreRequest(url="https://example.org", visual_capture={}).model_dump()
    assert "regions" not in stable_request(req)["visual_capture"]


async def test_region_policy_changes_rejected_before_browser(region_site, tmp_path, monkeypatch):
    base, hits = region_site
    await explore(request(base + "/image", visual_capture={"regions": {}}), tmp_path)
    before = dict(hits)
    with pytest.raises(ValueError):
        await explore(request(base + "/image", visual_capture={"regions": {"viewport": True}}), tmp_path)
    assert dict(hits) == before


async def test_actual_region_ocr_retains_fixture_cells(region_site, tmp_path):
    root = os.environ.get("MAGIC_TEST_VISUAL_MODELS")
    if not root:
        pytest.skip("Local OCR model files are required")
    import hashlib

    files = {"detection": "PP-OCRv6_det_small.onnx", "recognition": "PP-OCRv6_rec_small.onnx"}
    models = {
        k: {
            "path": str(Path(root) / name),
            "sha256": hashlib.sha256((Path(root) / name).read_bytes()).hexdigest(),
        }
        for k, name in files.items()
    }
    base, _ = region_site
    result, _ = await explore(
        request(base + "/image", visual_capture={"regions": {}, "ocr": models}), tmp_path
    )
    rows = assets(result)
    text = {r["text"] for row in rows for r in row["ocr"]["regions"]}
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
    assert expected <= text
    assert all(row["ocr"]["structure_verified"] is False for row in rows)
