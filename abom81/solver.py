"""
Local CAPTCHA solving — free, offline, no paid API dependency.
=============================================================
Two open-source approaches, so common CAPTCHAs are solved on your own machine:

  • reCAPTCHA v2 (audio)  — request the audio challenge, transcribe it with
    faster-whisper (CTranslate2, CPU-friendly), submit the text. This is the
    classic, reliable local bypass for reCAPTCHA v2.
  • hCaptcha (visual)     — delegate to `hcaptcha-challenger` (ONNX vision models)
    if it's installed.

Paid solvers (2captcha/capsolver) remain in the arsenal as the last rung; this
module is tried first so most solves cost nothing.

The audio transcription core is testable standalone. The browser flows drive a
Playwright/patchright page and need a live challenge to exercise fully.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

_WHISPER = None  # lazy singleton


def _get_whisper(model_size: str = "small"):
    """Load faster-whisper once. Downloads the model on first use."""
    global _WHISPER
    if _WHISPER is None:
        from faster_whisper import WhisperModel
        _WHISPER = WhisperModel(model_size, device="cpu", compute_type="int8")
    return _WHISPER


def transcribe_audio(source, model_size: str = "small") -> str:
    """
    Transcribe an audio file (path or bytes) to text. Used to read reCAPTCHA
    audio challenges. Returns the lowercased transcript.
    """
    path = source
    tmp = None
    if isinstance(source, (bytes, bytearray)):
        tmp = tempfile.NamedTemporaryFile(suffix=".mp3", delete=False)
        tmp.write(source)
        tmp.flush()
        tmp.close()
        path = tmp.name
    try:
        model = _get_whisper(model_size)
        segments, _ = model.transcribe(str(path), language="en")
        text = " ".join(seg.text for seg in segments).strip().lower()
        return text
    finally:
        if tmp:
            try:
                Path(tmp.name).unlink()
            except Exception:
                pass


def available() -> dict:
    """Report which local solvers are installed."""
    out = {"recaptcha_audio": False, "recaptcha_image": False, "hcaptcha": False}
    try:
        import faster_whisper  # noqa: F401
        out["recaptcha_audio"] = True
    except Exception:
        pass
    # image-grid solver needs onnxruntime (present) + huggingface_hub for the model
    try:
        import onnxruntime  # noqa: F401
        import huggingface_hub  # noqa: F401
        out["recaptcha_image"] = True
    except Exception:
        pass
    try:
        import hcaptcha_challenger  # noqa: F401
        out["hcaptcha"] = True
    except Exception:
        pass
    import os
    out["hcaptcha_image"] = bool(os.getenv("ABOM81_HCAPTCHA_MODEL")) and out["recaptcha_image"]
    return out


# ---------------------------------------------------------------------------
# reCAPTCHA image-grid solver — local ONNX classifier (no torch/ultralytics)
# ---------------------------------------------------------------------------
_RECAPTCHA_ONNX = None
_RECAPTCHA_NAMES: dict = {}
_RECAPTCHA_TRIED = False
_RECAPTCHA_REPO = "DannyLuna/recaptcha-classification-57k"
_RECAPTCHA_FILE = "recaptcha_classification_57k.onnx"

# reCAPTCHA prompt phrase → model class label.
_PROMPT_TO_CLASS = {
    "bicycle": "Bicycle", "bicycles": "Bicycle", "bridge": "Bridge", "bridges": "Bridge",
    "bus": "Bus", "buses": "Bus", "car": "Car", "cars": "Car", "chimney": "Chimney",
    "chimneys": "Chimney", "crosswalk": "Crosswalk", "crosswalks": "Crosswalk",
    "fire hydrant": "Hydrant", "fire hydrants": "Hydrant", "hydrant": "Hydrant",
    "motorcycle": "Motorcycle", "motorcycles": "Motorcycle", "mountain": "Mountain",
    "mountains": "Mountain", "mountains or hills": "Mountain", "palm tree": "Palm",
    "palm trees": "Palm", "stair": "Stair", "stairs": "Stair", "tractor": "Tractor",
    "tractors": "Tractor", "traffic light": "Traffic Light", "traffic lights": "Traffic Light",
}


def _load_recaptcha_model():
    """Lazy-load the ONNX classifier (downloaded once to the HF cache, not the repo)."""
    global _RECAPTCHA_ONNX, _RECAPTCHA_NAMES, _RECAPTCHA_TRIED
    if _RECAPTCHA_TRIED:
        return _RECAPTCHA_ONNX
    _RECAPTCHA_TRIED = True
    try:
        import ast
        import onnxruntime as ort
        from huggingface_hub import hf_hub_download
        path = hf_hub_download(_RECAPTCHA_REPO, _RECAPTCHA_FILE)
        _RECAPTCHA_ONNX = ort.InferenceSession(path, providers=["CPUExecutionProvider"])
        _RECAPTCHA_NAMES = ast.literal_eval(
            _RECAPTCHA_ONNX.get_modelmeta().custom_metadata_map["names"])
    except Exception:
        _RECAPTCHA_ONNX = None
    return _RECAPTCHA_ONNX


def classify_hcaptcha_tile(image, size: int = 640) -> dict:
    """
    Classify an hCaptcha tile with a bring-your-own ONNX classifier set via
    ABOM81_HCAPTCHA_MODEL="repo_id:filename" (any ultralytics-YOLO-cls ONNX on the
    Hub). Uses the same onnxruntime path as reCAPTCHA — no torch. Returns a
    structured dependency error until a model is configured.
    """
    import os
    from abom81 import errors
    spec = os.getenv("ABOM81_HCAPTCHA_MODEL", "")
    if ":" not in spec:
        return errors.error("dependency", "no hCaptcha model configured — set "
                            "ABOM81_HCAPTCHA_MODEL='repo_id:filename'")
    repo, _, fname = spec.partition(":")
    sess = _load_onnx_classifier(repo, fname)
    if sess is None:
        return errors.error("dependency", f"could not load hCaptcha model {spec}")
    return _run_classifier(sess, image, size)


_ONNX_CACHE: dict = {}


def _load_onnx_classifier(repo: str, fname: str):
    """Load (and cache) any ultralytics-YOLO-cls ONNX from the Hub — reads its class
    names from metadata. Shared by the reCAPTCHA + hCaptcha classifiers."""
    key = f"{repo}:{fname}"
    if key in _ONNX_CACHE:
        return _ONNX_CACHE[key]
    try:
        import ast
        import onnxruntime as ort
        from huggingface_hub import hf_hub_download
        path = hf_hub_download(repo, fname)
        sess = ort.InferenceSession(path, providers=["CPUExecutionProvider"])
        sess._abom_names = ast.literal_eval(sess.get_modelmeta().custom_metadata_map["names"])
        _ONNX_CACHE[key] = sess
    except Exception:
        _ONNX_CACHE[key] = None
    return _ONNX_CACHE[key]


def _run_classifier(sess, image, size: int, names: dict = None) -> dict:
    import io
    import numpy as np
    from PIL import Image
    names = names or getattr(sess, "_abom_names", {})
    data = image if isinstance(image, (bytes, bytearray)) else open(image, "rb").read()
    im = Image.open(io.BytesIO(data)).convert("RGB").resize((size, size))
    x = (np.asarray(im).astype("float32") / 255.0).transpose(2, 0, 1)[None]
    out = sess.run(None, {sess.get_inputs()[0].name: x})[0][0]
    order = out.argsort()[::-1]
    return {"ok": True, "label": names[int(order[0])],
            "confidence": round(float(out[order[0]]), 3),
            "top3": [(names[int(i)], round(float(out[i]), 3)) for i in order[:3]]}


def classify_captcha_tile(image, size: int = 640) -> dict:
    """Classify one reCAPTCHA tile image (path/bytes) → {label, confidence, top3}."""
    from abom81 import errors
    sess = _load_recaptcha_model()
    if sess is None:
        return errors.error("dependency", "reCAPTCHA image model unavailable "
                            "(needs onnxruntime + huggingface_hub; model auto-downloads)")
    return _run_classifier(sess, image, size, _RECAPTCHA_NAMES)


async def solve_recaptcha_v2_image(page, timeout_ms: int = 30000, max_rounds: int = 4) -> dict:
    """
    Solve a reCAPTCHA v2 IMAGE challenge locally: read the target class from the
    prompt, screenshot each grid tile, classify it with the ONNX model, click the
    matches, and verify — looping over the fade-in rounds. Free/offline; complements
    the audio path. Returns the g-recaptcha-response token on success. (Like the
    audio flow, a live solve still needs a non-flagged IP.)
    """
    from abom81 import errors
    if _load_recaptcha_model() is None:
        return errors.error("dependency", "reCAPTCHA image model unavailable")
    try:
        anchor = page.frame_locator("iframe[src*='recaptcha/api2/anchor']")
        await anchor.locator("#recaptcha-anchor").click(timeout=timeout_ms)
        await page.wait_for_timeout(1500)
        tok = await _grab_token(page)
        if tok:
            return {"solved": True, "method": "checkbox", "token_len": len(tok)}

        challenge = page.frame_locator("iframe[src*='recaptcha/api2/bframe']")
        for _ in range(max_rounds):
            prompt = (await challenge.locator(".rc-imageselect-desc-no-canonical, "
                      ".rc-imageselect-desc").inner_text(timeout=timeout_ms)).lower()
            target = next((c for phrase, c in _PROMPT_TO_CLASS.items() if phrase in prompt), None)
            if not target:
                return errors.error("unsupported", f"target not in model classes: {prompt!r}",
                                    solved=False)
            tiles = challenge.locator("td.rc-imageselect-tile")
            n = await tiles.count()
            clicked = 0
            for i in range(n):
                shot = await tiles.nth(i).screenshot()
                res = classify_captcha_tile(shot)
                if res.get("ok") and res["label"] == target and res["confidence"] > 0.5:
                    await tiles.nth(i).click()
                    clicked += 1
                    await page.wait_for_timeout(200)
            await challenge.locator("#recaptcha-verify-button").click()
            await page.wait_for_timeout(2000)
            tok = await _grab_token(page)
            if tok:
                return {"solved": True, "method": "image", "target": target,
                        "clicked": clicked, "token_len": len(tok)}
        return errors.error("blocked", "image challenge not solved within round limit",
                            solved=False)
    except Exception as e:
        return {**errors.from_exception(e), "solved": False}


# ---------------------------------------------------------------------------
# Browser flows — drive a Playwright/patchright page through the audio challenge
# ---------------------------------------------------------------------------
def _normalize_transcript(text: str) -> str:
    """reCAPTCHA audio answers are space-separated tokens; digits spelled out are
    accepted either way. Keep it simple: collapse whitespace, strip punctuation."""
    import re
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", text or "")).strip().lower()


async def _grab_token(page) -> str | None:
    """Read the g-recaptcha-response token — non-empty means the solve succeeded."""
    try:
        return await page.evaluate(
            "() => { const t = document.getElementById('g-recaptcha-response');"
            " return t && t.value ? t.value : "
            " (window.grecaptcha ? (grecaptcha.getResponse ? grecaptcha.getResponse() : '') : ''); }")
    except Exception:
        return None


async def solve_recaptcha_v2_audio(page, timeout_ms: int = 30000, attempts: int = 3) -> dict:
    """
    Solve a reCAPTCHA v2 on the current page via the audio challenge.

    Clicks the checkbox, switches to audio, downloads + transcribes the clip with
    faster-whisper, submits, and retries on Google's "multiple solutions required"
    reload. Returns a structured result with the g-recaptcha-response token on
    success. Requires faster-whisper + httpx + a browser page.
    """
    import httpx
    from abom81 import errors
    try:
        anchor = page.frame_locator("iframe[src*='recaptcha/api2/anchor']")
        await anchor.locator("#recaptcha-anchor").click(timeout=timeout_ms)
        # A plain checkbox click sometimes solves outright (low suspicion).
        await page.wait_for_timeout(1500)
        tok = await _grab_token(page)
        if tok:
            return {"solved": True, "method": "checkbox", "token_len": len(tok),
                    "note": "Passed on checkbox alone (no challenge shown)."}

        challenge = page.frame_locator("iframe[src*='recaptcha/api2/bframe']")
        await challenge.locator("#recaptcha-audio-button").click(timeout=timeout_ms)
        await page.wait_for_timeout(1200)

        # Google IP-reputation soft-block fires before any challenge is offered.
        try:
            btxt = (await challenge.locator("body").inner_text(timeout=4000)).lower()
            if "automated queries" in btxt or "try again later" in btxt:
                return errors.error("blocked",
                                    "Google served its IP-reputation block ('automated "
                                    "queries') instead of a challenge — needs a cleaner "
                                    "(residential) IP, not a code fix.",
                                    solved=False, block="google_ip_reputation")
        except Exception:
            pass

        transcripts = []
        for attempt in range(attempts):
            try:
                link = challenge.locator(".rc-audiochallenge-tdownload-link")
                await link.wait_for(timeout=timeout_ms)
                src = await link.get_attribute("href")
            except Exception:
                src = await challenge.locator("audio#audio-source").get_attribute("src")
            if not src:
                return errors.error("unsupported", "audio challenge not offered "
                                    "(Google may be blocking automated audio)",
                                    solved=False, attempts=attempt)
            from urllib.parse import urljoin
            src = urljoin(page.url, src)  # resolve relative hrefs against the page origin
            async with httpx.AsyncClient(timeout=30, follow_redirects=True) as c:
                audio = (await c.get(src)).content
            transcript = _normalize_transcript(transcribe_audio(audio))
            transcripts.append(transcript)

            await challenge.locator("#audio-response").fill(transcript)
            await challenge.locator("#recaptcha-verify-button").click()
            await page.wait_for_timeout(2000)

            tok = await _grab_token(page)
            if tok:
                return {"solved": True, "method": "audio", "transcript": transcript,
                        "token_len": len(tok), "attempts": attempt + 1,
                        "note": "Audio challenge transcribed and accepted."}
            # error → a reload button appears; try a fresh clip
            try:
                await challenge.locator("#recaptcha-reload-button").click(timeout=5000)
                await page.wait_for_timeout(1000)
            except Exception:
                break

        return errors.error("blocked", "audio transcribed but not accepted after retries",
                            solved=False, transcripts=transcripts, attempts=attempts)
    except Exception as e:
        from abom81 import errors as _e
        return {**_e.from_exception(e), "solved": False}


async def demo_recaptcha_audio(url: str = "https://www.google.com/recaptcha/api2/demo",
                               headless: bool = True, engine: str = "patchright") -> dict:
    """
    END-TO-END reCAPTCHA v2 demo: launch a real (stealth) browser, load a page with
    a reCAPTCHA, and solve it locally via the audio challenge. Returns the solve
    result plus whether the page's own success state was reached. Honest about
    Google's anti-automation: reports exactly where it got if blocked.
    """
    from abom81 import errors
    launched = None
    try:
        if engine == "patchright":
            from patchright.async_api import async_playwright
        else:
            from playwright.async_api import async_playwright
    except Exception as e:
        return errors.from_exception(e, note="browser engine not installed")

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=headless)
            ctx = await browser.new_context()
            page = await ctx.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            launched = True
            result = await solve_recaptcha_v2_audio(page)
            # If it's the Google demo, submitting reveals a success page.
            page_success = None
            if result.get("solved"):
                try:
                    await page.click("#recaptcha-demo-submit", timeout=4000)
                    await page.wait_for_timeout(1500)
                    body = (await page.content()).lower()
                    page_success = "verification success" in body or "success" in body
                except Exception:
                    page_success = None
            await browser.close()
            return {**result, "url": url, "engine": engine,
                    "browser_launched": launched, "page_success": page_success}
    except Exception as e:
        return {**errors.from_exception(e, url=url, browser_launched=bool(launched)),
                "solved": False}


async def solve_hcaptcha_vlm(image_bytes: bytes, prompt: str) -> dict:
    """
    Solve an hCaptcha challenge image with a local vision-language model
    (Qwen2.5-VL-3B / dots.ocr). Generalizes across challenge types where a fixed
    ONNX classifier fails. Returns None-equivalent if no VLM is installed.

    Per the 2026 research, a LoRA-tuned Qwen2.5-VL-7B hits 96%+ on grid CAPTCHAs.
    Interface is ready; loading the model is an install-time capability.
    """
    try:
        import torch  # noqa: F401
        from transformers import AutoModelForCausalLM  # noqa: F401
    except Exception:
        return {"solved": False, "note": "VLM not installed (pip install torch transformers; "
                "model Qwen/Qwen2.5-VL-3B-Instruct)"}
    # model = AutoModelForImageTextToText.from_pretrained('Qwen/Qwen2.5-VL-3B-Instruct')
    # -> feed image + prompt -> parse grid coordinates. Heavy; wired, not auto-loaded.
    return {"solved": False, "note": "VLM present but inference not auto-run (heavy). Wire model load to enable."}


_HC_SIGNAL_NOTES = {
    "EXECUTION_TIMEOUT": "hcaptcha challenge timed out",
    "FAILURE": "hcaptcha challenge failed",
    "RETRY": "hcaptcha challenge retrying",
    "START": "hcaptcha challenge started",
    "QR_DATA_NOT_FOUND": "hcaptcha challenge data missing",
}


async def _capture_hsw_text(page) -> str | None:
    """Capture hCaptcha's hsw.js (msgpack decoder) text from the live page.

    AgentV installs its /getcaptcha/ response listener only when constructed,
    which is after the page already loaded, so it misses the one-time hsw.js
    fetch. We register our own listener, reload to re-trigger it, and return
    the script text for manual injection.
    """
    captured: list[str] = []

    async def on_response(response):
        if response.url.endswith("/hsw.js") and not captured:
            try:
                captured.append(await response.text())
            except Exception:
                pass

    page.on("response", on_response)
    try:
        await page.reload(wait_until="domcontentloaded", timeout=30000)
        try:
            await page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            pass
        await page.wait_for_timeout(1500)
    finally:
        page.remove_listener("response", on_response)
    return captured[0] if captured else None


async def solve_hcaptcha(page) -> dict:
    """Solve hCaptcha on a live Playwright page via hcaptcha-challenger.

    The 0.19.x agent (AgentV) intercepts hCaptcha's /getcaptcha/ payload and
    drives the browser through the visual challenge. Its reasoners are
    provider-agnostic, so we inject the OpenAI-backed ChatProvider from
    abom81.openai_provider (no Gemini key required). hsw.js is captured and
    injected manually because AgentV's listener attaches after page load.
    """
    try:
        from hcaptcha_challenger.agent.challenger import AgentV, AgentConfig, RoboticArm  # noqa: F401
        from hcaptcha_challenger.tools.image_classifier import ImageClassifier
        from hcaptcha_challenger.tools.challenge_router import ChallengeRouter
        from hcaptcha_challenger.tools.spatial.point import SpatialPointReasoner
        from hcaptcha_challenger.tools.spatial.path import SpatialPathReasoner
        from abom81.openai_provider import OpenAIChatProvider
        from abom81.hcaptcha_canvas import CanvasRoboticArm
    except Exception:
        return {"solved": False, "note": "hcaptcha-challenger not installed "
                "(uv pip install hcaptcha-challenger); VLM path also via solve_hcaptcha_vlm"}

    provider = OpenAIChatProvider()
    if not provider.configured:
        return {"solved": False, "note": "hcaptcha-challenger needs an LLM backend: "
                "set ABOM81_OPENAI_API_KEY (or Keychain SecretBridge id) for its reasoners"}

    try:
        hsw_text = await _capture_hsw_text(page)
        if hsw_text:
            await page.evaluate(hsw_text)
            ready = await page.evaluate(
                "() => typeof hsw === 'function' ? true : false")
            if not ready:
                return {"solved": False, "note": "hsw.js injected but hsw global missing"}

        config = AgentConfig(
            GEMINI_API_KEY="not-used-openai-provider",  # plain str: validator rejects SecretStr
            RETRY_ON_FAILURE=True,
        )
        # CanvasRoboticArm: canvas-rendered 3x3 grids have no DOM .task nodes,
        # so the stock binary solver can't click; this subclass screenshots the
        # grid and clicks measured tile coordinates. Select/drag-drop paths in
        # the stock arm already use page-space clicks and are inherited as-is.
        arm = CanvasRoboticArm(page=page, config=config)
        arm._challenge_router = ChallengeRouter(
            gemini_api_key="", model=None, provider=provider)
        arm._image_classifier = ImageClassifier(
            gemini_api_key="", model=None, provider=provider)
        arm._spatial_point_reasoner = SpatialPointReasoner(
            gemini_api_key="", model=None, provider=provider)
        arm._spatial_path_reasoner = SpatialPathReasoner(
            gemini_api_key="", model=None, provider=provider)
        agent = AgentV(page=page, agent_config=config)
        agent.robotic_arm = arm

        # Trigger the challenge so /getcaptcha/ actually fires.
        try:
            await arm.click_checkbox()
        except Exception:
            pass

        signal = await agent.wait_for_challenge()
        name = getattr(signal, "name", str(signal))
        if name == "SUCCESS":
            return {"solved": True, "method": "hcaptcha-challenger",
                    "note": "hcaptcha-challenger solved the challenge"}
        return {"solved": False,
                "note": _HC_SIGNAL_NOTES.get(name, f"hcaptcha challenge signal: {name}"),
                "error": {"kind": "blocked", "detail": name}}
    except Exception as e:
        return {"solved": False, "note": f"{type(e).__name__}: {str(e)[:150]}"}


async def auto_solve(page, captcha_type: str) -> dict:
    """Route to the right local solver by captcha type."""
    ct = (captcha_type or "").lower()
    if "hcaptcha" in ct:
        return await solve_hcaptcha(page)
    if "recaptcha" in ct or "turnstile" in ct:
        # Turnstile has no audio path; for reCAPTCHA v2 try audio first (most
        # reliable), then fall back to the local image-grid classifier.
        res = await solve_recaptcha_v2_audio(page)
        if not res.get("solved") and available().get("recaptcha_image"):
            img = await solve_recaptcha_v2_image(page)
            if img.get("solved"):
                return img
        return res
    return {"solved": False, "note": f"no local solver for '{captcha_type}'"}
