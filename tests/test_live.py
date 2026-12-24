"""
Live integration suite — proves the toolkit pulls real data off real sites.
===========================================================================
Opt-in (see conftest.py). Each test asserts on ACTUAL returned data (row counts,
mechanism, structure) so "I think it still works" becomes "I know it does."

A test distinguishes two failure modes:
  • the endpoint is down / rate-limited / network flaked  → pytest.skip (not our bug)
  • the endpoint answered but our code got it wrong        → assert fails (our bug)

The `_skip_if_down` helper enforces that split: a structured network/timeout/rate_limit
error skips; anything else is a real assertion.

Run:  python -m pytest tests/test_live.py --run-live -q
"""

import asyncio

import pytest

pytestmark = pytest.mark.live

# Stable, public, mostly auth-free endpoints (verified live).
NYC_311 = "https://data.cityofnewyork.us/resource/erm2-nwe9.json"
GITHUB_REPOS = "https://api.github.com/repositories?since=0"
ARCGIS_QUERY = ("https://sampleserver6.arcgisonline.com/arcgis/rest/services/"
                "Census/MapServer/3/query?where=1%3D1&outFields=*&f=json&resultRecordCount=50")


def _skip_if_down(result: dict, what: str):
    """Skip (not fail) when the failure is the endpoint's fault, not ours."""
    if isinstance(result, dict) and result.get("ok") is False:
        kind = (result.get("error") or {}).get("kind")
        if kind in ("network", "timeout", "rate_limited", "blocked"):
            pytest.skip(f"{what}: endpoint unavailable ({kind})")


# ---------------------------------------------------------------------------
# Pagination — every mechanism against a real API
# ---------------------------------------------------------------------------
def test_live_socrata_offset():
    from abom81 import pagination
    r = pagination.paginate(f"{NYC_311}?$limit=100", page_size=100, max_pages=3)
    _skip_if_down(r, "socrata")
    assert r["ok"] and r["mechanism"] == "offset"
    assert r["n"] >= 200, f"expected multi-page rows, got {r['n']}"
    assert isinstance(r["records"][0], dict) and "unique_key" in r["records"][0]


def test_live_github_link_header():
    from abom81 import pagination
    r = pagination.paginate(GITHUB_REPOS, page_size=100, max_pages=2)
    _skip_if_down(r, "github")
    assert r["ok"] and r["mechanism"] == "link_header"
    assert r["n"] >= 150
    assert "full_name" in r["records"][0]


def test_live_arcgis_featureserver():
    from abom81 import pagination
    r = pagination.paginate(ARCGIS_QUERY, page_size=50, max_pages=1)
    _skip_if_down(r, "arcgis")
    assert r["ok"] and r["n"] >= 1
    # ArcGIS rows are unwrapped from {attributes:{...}}
    assert isinstance(r["records"][0], dict)


def test_live_max_page_size_probe():
    from abom81 import pagination
    r = asyncio.run(pagination.max_page_size(NYC_311))
    if r.get("size_param") is None:
        pytest.skip("socrata: prober found no size param (endpoint changed?)")
    assert r["size_param"] == "$limit"
    assert r["max_size"] >= 1000  # Socrata honours far more than the UI's 1000


# ---------------------------------------------------------------------------
# Parallel harvest — throughput path
# ---------------------------------------------------------------------------
def test_live_parallel_socrata_harvest():
    from abom81 import fastapi_harvest
    r = asyncio.run(fastapi_harvest.harvest_socrata(NYC_311, page_size=1000,
                                                    concurrency=4, max_records=3000))
    _skip_if_down(r, "socrata-harvest")
    assert r["ok"] and r["n"] >= 3000
    assert r["rows_per_sec"] and r["rows_per_sec"] > 0


# ---------------------------------------------------------------------------
# Fetch + structured errors on a real site
# ---------------------------------------------------------------------------
def test_live_smart_fetch_ok():
    from abom81 import fetch
    r = fetch.smart_fetch("https://example.com")
    if not r.status:
        pytest.skip("example.com unreachable")
    assert r.ok() and r.status == 200 and len(r.html) > 200


def test_live_structured_error_dead_host():
    from abom81 import pagination
    r = pagination.paginate("https://no-such-host-abom81-9z9z9z.example/x.json")
    assert r["ok"] is False and r["error"]["kind"] in ("network", "timeout")


def test_live_structured_error_404():
    from abom81 import pagination
    r = pagination.paginate("https://data.cityofnewyork.us/resource/zzzz-zzzz.json")
    # Socrata may answer 404 (not_found) or 400 (network bucket) for a bad id.
    assert r["ok"] is False and r["error"]["kind"] in ("not_found", "network")


# ---------------------------------------------------------------------------
# Incremental — conditional GET actually 304s on a static resource
# ---------------------------------------------------------------------------
def test_live_conditional_get_304(tmp_path, monkeypatch):
    from abom81 import incremental
    monkeypatch.setattr(incremental, "_STATE_DIR", tmp_path)
    name = "live_etag"
    url = "https://raw.githubusercontent.com/git/git/master/README.md"
    r1 = incremental.conditional_fetch(url, name)
    assert r1.get("status") == 200 and r1.get("changed") is True
    assert r1.get("etag") and r1.get("content")
    r2 = incremental.conditional_fetch(url, name)
    assert r2.get("status") == 304 and r2.get("changed") is False
    assert "content" not in r2


# ---------------------------------------------------------------------------
# harvest_auto — one call routes a raw API URL to the right strategy + pulls data
# ---------------------------------------------------------------------------
def test_live_harvest_auto_routes_api():
    import mcp_server
    r = asyncio.run(mcp_server.harvest_auto(GITHUB_REPOS, max_records=300))
    _skip_if_down(r, "github-harvest-auto")
    assert r["ok"] and r["executed"] and r["strategy"] == "api_pagination"
    assert r["n"] >= 200


def test_live_harvest_auto_socrata():
    import mcp_server
    r = asyncio.run(mcp_server.harvest_auto(NYC_311, max_records=2000))
    _skip_if_down(r, "socrata-harvest-auto")
    assert r["ok"] and r["executed"] and r["strategy"] == "socrata_parallel_harvest"
    assert r["n"] >= 2000


# ---------------------------------------------------------------------------
# reCAPTCHA image-grid classifier (downloads the ONNX model on first run)
# ---------------------------------------------------------------------------
def test_live_recaptcha_image_classifier():
    from abom81 import solver
    if not solver.available().get("recaptcha_image"):
        pytest.skip("onnxruntime/huggingface_hub not installed")
    from PIL import Image, ImageDraw
    import io
    img = Image.new("RGB", (120, 300), "black")
    d = ImageDraw.Draw(img)
    for i, c in enumerate(["red", "yellow", "green"]):
        d.ellipse([30, 20 + i * 95, 90, 80 + i * 95], fill=c)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    r = solver.classify_captcha_tile(buf.getvalue())
    if not r.get("ok"):
        pytest.skip(f"model unavailable: {r.get('error')}")
    # a drawn traffic light should classify as Traffic Light
    assert r["label"] == "Traffic Light", r["top3"]


# ---------------------------------------------------------------------------
# Anti-bot reactor — the Camoufox stealth tier passes its own leak self-audit
# ---------------------------------------------------------------------------
def test_live_stealth_leakfree():
    from abom81 import stealth
    if not stealth.available():
        pytest.skip("camoufox not installed (browsers extra)")
    r = asyncio.run(stealth.stealth_fetch("https://example.com", warm=True, leak_check=True))
    _skip_if_down(r, "example.com")
    assert r.get("ok"), r.get("error")
    assert r["status"] == 200 and r["engine"] == "camoufox"
    leaks = r.get("leaks", {})
    assert leaks.get("checked") and leaks.get("clean"), f"automation tells: {leaks.get('tells')}"
    assert leaks.get("coherent") is True, f"incoherent fingerprint: {leaks}"


def test_live_stealth_detection_page():
    # bot.sannysoft.com runs the classic detection battery; a real browser with a
    # coherent fingerprint should not flag webdriver.
    from abom81 import stealth
    if not stealth.available():
        pytest.skip("camoufox not installed")
    r = asyncio.run(stealth.stealth_fetch("https://bot.sannysoft.com/", warm=False,
                                          leak_check=True, timeout_ms=45000))
    _skip_if_down(r, "browser test page")
    assert r.get("ok"), r.get("error")
    # our own JS audit is the assertion (page HTML layout is brittle to parse)
    assert r["leaks"].get("clean"), r["leaks"].get("tells")


# ---------------------------------------------------------------------------
# Real vision OCR — render a table image, read it back
# ---------------------------------------------------------------------------
def test_live_vision_ocr_table():
    import io
    from PIL import Image, ImageDraw, ImageFont
    from abom81 import vision
    if not vision.available().get("ocr_cluster"):
        pytest.skip("rapidocr not installed")
    img = Image.new("RGB", (640, 240), "white")
    d = ImageDraw.Draw(img)
    try:
        f = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial.ttf", 24)
    except Exception:
        f = ImageFont.load_default()
    grid = [["Name", "City", "Amount"], ["Acme", "Reno", "1200"],
            ["Beta", "Austin", "875"], ["Gamma", "Boise", "4310"]]
    for ri, row in enumerate(grid):
        for ci, cell in enumerate(row):
            d.text((30 + ci * 210, 20 + ri * 50), cell, fill="black", font=f)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    r = vision.screenshot_to_table(buf.getvalue())
    assert r["ok"] and r["n_rows"] == 3
    assert r["headers"][0].lower().startswith("name")


# ---------------------------------------------------------------------------
# Real whisper transcription (the reCAPTCHA-audio core)
# ---------------------------------------------------------------------------
def test_live_whisper_transcribe(tmp_path):
    import shutil
    import subprocess
    from abom81 import solver
    if not shutil.which("say"):
        pytest.skip("macOS 'say' not available to synthesize audio")
    aiff = tmp_path / "c.aiff"
    subprocess.run(["say", "-o", str(aiff), "four one six two"], check=True)
    text = solver.transcribe_audio(str(aiff))
    digits = "".join(ch for ch in text if ch.isdigit())
    # whisper may emit words or digits; both normalise to the same numbers
    words = {"four": "4", "one": "1", "six": "6", "two": "2"}
    norm = text
    for w, dgt in words.items():
        norm = norm.replace(w, dgt)
    got = "".join(ch for ch in norm if ch.isdigit())
    assert "4162" in (digits or got) or got == "4162"


# ---------------------------------------------------------------------------
# Full reCAPTCHA audio-solve pipeline against a faithful local mock
# (proves the browser DOM flow + audio download + transcribe + token, with no
#  dependence on Google's IP tolerance).
# ---------------------------------------------------------------------------
def test_live_recaptcha_pipeline_mock(tmp_path):
    import shutil
    import subprocess
    import http.server
    import socketserver
    import socket
    import threading
    if not shutil.which("say"):
        pytest.skip("macOS 'say' not available")
    try:
        from patchright.async_api import async_playwright  # noqa: F401
    except Exception:
        pytest.skip("patchright browser not installed")

    d = tmp_path
    subprocess.run(["say", "-o", str(d / "challenge.wav"),
                    "--data-format=LEF32@22050", "seven three nine two five"], check=True)
    (d / "anchor.html").write_text(
        '<span id="recaptcha-anchor" role="checkbox" aria-checked="false" '
        'onclick="this.setAttribute(\'aria-checked\',\'true\')">cb</span>')
    (d / "bframe.html").write_text(
        '<button id="recaptcha-audio-button" onclick="ac.style.display=\'block\'">a</button>'
        '<div id="ac" style="display:none">'
        '<a class="rc-audiochallenge-tdownload-link" href="/challenge.wav">d</a>'
        '<input id="audio-response"/>'
        '<button id="recaptcha-verify-button" onclick="v()">v</button>'
        '<button id="recaptcha-reload-button">r</button></div>'
        '<script>function v(){let x=audio_response.value.replace(/[^0-9]/g,"");'
        'let w={seven:7,three:3,nine:9,two:2,five:5};let t=audio_response.value.toLowerCase();'
        'for(k in w)t=t.split(k).join(w[k]);let g=t.replace(/[^0-9]/g,"");'
        'if(g==="73925"||x==="73925")parent.postMessage("SOLVED","*")}'
        'var audio_response=document.getElementById("audio-response")</script>')
    (d / "page.html").write_text(
        '<iframe name="a" style="width:300px;height:80px"></iframe>'
        '<iframe name="b" style="width:400px;height:300px"></iframe>'
        '<textarea id="g-recaptcha-response" style="display:none"></textarea>'
        '<script>document.querySelectorAll("iframe")[0].src="/anchor.html?recaptcha/api2/anchor";'
        'document.querySelectorAll("iframe")[1].src="/bframe.html?recaptcha/api2/bframe";'
        'onmessage=e=>{if(e.data==="SOLVED")'
        'document.getElementById("g-recaptcha-response").value="TOK_"+Date.now()}</script>')

    class S(socketserver.TCPServer):
        allow_reuse_address = True

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

    def handler(*a, **k):
        return QuietHandler(*a, directory=str(d), **k)

    srv = S(("127.0.0.1", 0), handler)
    port = srv.server_address[1]
    worker = threading.Thread(target=srv.serve_forever, daemon=True)
    worker.start()
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            break
        except OSError:
            import time
            time.sleep(0.1)

    async def run():
        from patchright.async_api import async_playwright
        from abom81 import solver
        async with async_playwright() as p:
            b = await p.chromium.launch(headless=True)
            pg = await (await b.new_context()).new_page()
            await pg.goto(f"http://127.0.0.1:{port}/page.html", wait_until="load")
            res = await solver.solve_recaptcha_v2_audio(pg, timeout_ms=15000)
            await b.close()
            return res

    try:
        res = asyncio.run(run())
    finally:
        srv.shutdown()
        srv.server_close()
        worker.join(timeout=5)
    assert res.get("solved") is True, res
    assert res.get("transcript") == "73925"
