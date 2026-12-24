"""Durable composited canvas crops with pixel-aware states and optional local OCR."""

import asyncio
import hashlib
import io
import json
import math
import os
import sys
import tempfile
from pathlib import Path

from .artifacts import atomic_write
from .batch import no_symlink
from .ui_dom import FRAME_SELECTOR
from .visual_spec import validate_ocr

LIMITS = {
    "visual_canvas_count_budget",
    "visual_image_pixel_budget",
    "visual_image_count_budget",
    "visual_image_byte_budget",
    "visual_total_byte_budget",
    "visual_capture_time_budget",
    "visual_region_count_budget",
    "visual_region_scan_budget",
}


def image_metadata(raw, max_pixels):
    from PIL import Image

    with Image.open(io.BytesIO(raw)) as image:
        if image.format != "PNG" or image.width * image.height > max_pixels:
            raise ValueError("visual_image_pixel_budget_or_format")
        pixels = image.convert("RGBA")
        return {
            "width": image.width,
            "height": image.height,
            "pixel_sha256": hashlib.sha256(pixels.tobytes()).hexdigest(),
        }


def receipt(path, raw):
    return {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}


def write_image(path, raw):
    no_symlink(path.parent)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(prefix=".image-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


async def recognize(path, options):
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "magic_scraper.visual_ocr_worker",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        payload = json.dumps({"image": str(path), "options": options.model_dump()}).encode()
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(payload), options.max_seconds)
        except TimeoutError:
            return {"status": "failed", "reason": "visual_ocr_time_budget", "regions": []}
        if (
            process.returncode
            or len(stdout) > options.max_text_chars * 12 + options.max_regions * 1000 + 10000
        ):
            return {"status": "failed", "reason": "visual_ocr_worker_failed", "regions": []}
        try:
            return validate_ocr(json.loads(stdout), options)
        except (ValueError, UnicodeError):
            return {"status": "failed", "reason": "visual_ocr_invalid_output", "regions": []}
    finally:
        if process.returncode is None:
            process.kill()
            await process.communicate()


async def capture(e, branch, page, frame):
    from .explore import LimitReached
    from playwright.async_api import TimeoutError as BrowserTimeout

    options = e.request.visual_capture
    values = []
    canvases = frame.locator("canvas")
    count = await canvases.count()
    if count > options.max_canvases_per_frame:
        e.defer(branch.active["action_id"], "visual_canvas_count_budget", count=count)
        raise LimitReached("visual_canvas_count_budget")
    viewport = page.viewport_size
    if not viewport:
        raise ValueError("visual_viewport_unavailable")
    candidates = []
    for index in range(count):
        element = canvases.nth(index)
        candidates.append((element, {"selector": await element.evaluate(FRAME_SELECTOR)}))
    from .visual_regions import candidates as region_candidates

    candidates.extend(await region_candidates(e, branch, page, frame))
    for element, item in candidates:
        selector = item["selector"]
        try:
            box = await element.bounding_box() if element is not None else {"x": 0, "y": 0, **viewport}
            if not box or (element is not None and not await element.is_visible()):
                continue
            left, top = max(0, math.floor(box["x"])), max(0, math.floor(box["y"]))
            right = min(viewport["width"], math.ceil(box["x"] + box["width"]))
            bottom = min(viewport["height"], math.ceil(box["y"] + box["height"]))
            if right <= left or bottom <= top:
                item["reason"] = (
                    "visual_region_outside_viewport" if "kind" in item else "visual_canvas_outside_viewport"
                )
                values.append(item)
                continue
            clip = {"x": left, "y": top, "width": right - left, "height": bottom - top}
            item.update(clip=clip, clipped=any(clip[k] != box[k] for k in clip))
            item["element_box" if "kind" in item else "canvas_box"] = box
            if clip["width"] * clip["height"] > options.max_image_pixels:
                raise ValueError("visual_image_pixel_budget")
            # No locator screenshot: it can scroll the page and alter the state being recorded.
            raw = await page.screenshot(
                type="png",
                clip=clip,
                scale="css",
                caret="hide",
                timeout=options.max_capture_seconds * 1000,
            )
            metadata = image_metadata(raw, options.max_image_pixels)
            key = hashlib.sha256(raw).hexdigest()
            item.update(asset_id=key, **metadata)
            if key not in e.visual_assets:
                if len(e.visual_assets) >= options.max_images:
                    raise ValueError("visual_image_count_budget")
                if len(raw) > options.max_image_bytes:
                    raise ValueError("visual_image_byte_budget")
                if (
                    sum(a["file"]["bytes"] for a in e.visual_assets.values()) + len(raw)
                    > options.max_total_bytes
                ):
                    raise ValueError("visual_total_byte_budget")
                path = e.output / "visual" / (key + ".png")
                no_symlink(path)
                write_image(path, raw)
                asset = {"id": key, "file": receipt(path, raw), **metadata}
                e.visual_assets[key] = asset
                if options.ocr:
                    asset["ocr_attempts"] = 1
                    asset["ocr"] = {"status": "failed", "reason": "visual_ocr_interrupted", "regions": []}
                    asset["ocr"] = await recognize(path, options.ocr)
            if e.visual_assets[key].get("ocr", {}).get("status") in ("failed", "partial"):
                e.defer(branch.active["action_id"], "visual_ocr_incomplete", asset_id=key)
        except Exception as exc:
            reason = (
                "visual_capture_time_budget"
                if isinstance(exc, BrowserTimeout)
                else str(exc)
                if isinstance(exc, ValueError)
                else "visual_capture:" + type(exc).__name__
            )
            e.defer(branch.active["action_id"], reason, selector=selector)
            if reason in LIMITS:
                raise LimitReached(reason) from exc
            # A failed crop cannot certify a UI state. Keep its branch retryable.
            raise ValueError(reason) from exc
        values.append(item)
    return values


def validate(e):
    options = e.request.visual_capture
    if options is None:
        if e.visual_assets or any("visual" in f for s in e.states.values() for f in s["frames"]):
            raise ValueError("Visual capture policy changed")
        return
    if len(e.visual_assets) > options.max_images:
        raise ValueError("Saved visual image count exceeds bound")
    total = 0
    for key, asset in e.visual_assets.items():
        path = e.output / "visual" / (key + ".png")
        if len(key) != 64 or any(c not in "0123456789abcdef" for c in key) or asset["id"] != key:
            raise ValueError("Visual image identity corrupt")
        no_symlink(path)
        no_symlink(path.parent)
        if (
            asset["file"]["path"] != str(path)
            or not path.is_file()
            or path.stat().st_size > options.max_image_bytes
        ):
            raise ValueError("Visual image missing or oversized")
        raw = path.read_bytes()
        if asset["file"] != receipt(path, raw) or asset["file"]["sha256"] != key:
            raise ValueError("Visual image hash corrupt")
        metadata = image_metadata(raw, options.max_image_pixels)
        if any(asset[k] != v for k, v in metadata.items()):
            raise ValueError("Visual pixel metadata corrupt")
        if options.ocr:
            validate_ocr(asset.get("ocr"), options.ocr)
            if type(asset.get("ocr_attempts")) is not int or asset["ocr_attempts"] < 1:
                raise ValueError("Visual OCR attempt count corrupt")
            if "ocr_last_retry_failure" in asset:
                validate_ocr(asset["ocr_last_retry_failure"], options.ocr)
                if asset["ocr_last_retry_failure"]["status"] != "failed":
                    raise ValueError("Visual OCR retry failure corrupt")
        elif any(k.startswith("ocr") for k in asset):
            raise ValueError("Visual OCR policy changed")
        total += len(raw)
    if total > options.max_total_bytes:
        raise ValueError("Saved visual bytes exceed bound")
    for state in e.states.values():
        for frame in state["frames"]:
            if "visual" not in frame:
                raise ValueError("Visual frame inventory missing")
            for item in frame["visual"]:
                if "asset_id" not in item:
                    if not item.get("reason"):
                        raise ValueError("Visual capture status missing")
                    continue
                asset = e.visual_assets.get(item["asset_id"])
                if asset is None or any(item[k] != asset[k] for k in ("pixel_sha256", "width", "height")):
                    raise ValueError("Visual state image reference corrupt")


def incomplete(e):
    return any(d["reason"].startswith(("visual_", "visual_capture:")) for d in e.deferred) or any(
        asset.get("ocr", {}).get("status") in ("failed", "partial") for asset in e.visual_assets.values()
    )


async def repair(e):
    options = e.request.visual_capture
    if options is None or options.ocr is None or not e.request.retry_failed:
        return
    for key, asset in sorted(e.visual_assets.items()):
        if asset["ocr"]["status"] == "observed":
            continue
        asset["ocr_attempts"] += 1
        result = await recognize(Path(asset["file"]["path"]), options.ocr)
        if result["status"] == "failed" and asset["ocr"]["status"] == "partial":
            # Retain useful prior observations if a retry fails before producing text.
            asset["ocr_last_retry_failure"] = result
        else:
            asset["ocr"] = result
            asset.pop("ocr_last_retry_failure", None)
        if asset["ocr"]["status"] == "observed":
            e.deferred = [
                d
                for d in e.deferred
                if not (d["reason"] == "visual_ocr_incomplete" and d.get("asset_id") == key)
            ]
        else:
            e.defer("", "visual_ocr_incomplete", asset_id=key)
        # Commit each result so a later timeout cannot discard completed local work.
        e.persist()


def export(e):
    references = {}
    for state in e.states.values():
        for frame in state["frames"]:
            for item in frame.get("visual", []):
                if "asset_id" in item:
                    references.setdefault(item["asset_id"], []).append(
                        {
                            "state_id": state["id"],
                            "url": frame["url"],
                            "frame_path": frame["frame_path"],
                            "target_id": frame.get("target_id"),
                            **item,
                        }
                    )
    assets = [
        {**asset, "observations": references.get(key, [])} for key, asset in sorted(e.visual_assets.items())
    ]
    manifest = e.output / "visual-assets.jsonl"
    raw = "".join(json.dumps(asset, ensure_ascii=False, sort_keys=True) + "\n" for asset in assets).encode()
    no_symlink(manifest)
    atomic_write(manifest, raw.decode())
    return {
        "visual_manifest": receipt(manifest, raw),
        **{"visual_image_" + key: asset["file"] for key, asset in sorted(e.visual_assets.items())},
    }


def prune(e):
    directory = e.output / "visual"
    no_symlink(directory)
    if not directory.exists():
        return
    for path in directory.iterdir():
        no_symlink(path)
        if path.is_file() and (
            path.name.startswith(".image-")
            or (
                path.suffix == ".png"
                and len(path.stem) == 64
                and all(c in "0123456789abcdef" for c in path.stem)
                and path.stem not in e.visual_assets
            )
        ):
            path.unlink()
