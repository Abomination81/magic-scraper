"""
Canvas-mode hCaptcha binary challenge for hcaptcha-challenger 0.19.x.

The 0.19.x binary solver clicks DOM nodes matching
``//div[@class='task' ...]``, but the current hCaptcha web client renders the
whole 3x3 grid inside a single <canvas> under ``div.challenge-view``, so those
nodes never exist and the stock method can never click anything.

This module subclasses RoboticArm and overrides challenge_image_label_binary:

  1. screenshot ``div.challenge-view`` (header + grid),
  2. crop the 9 tiles with the measured grid geometry below,
  3. ask the OpenAI-backed ChatProvider for the selected tiles as integer
     row-major indices (0-8). Integer indices avoid the ordering ambiguity in
     ImageBinaryChallenge.box_2d, whose field description says [x, y] but whose
     convert_box_to_boolean_matrix unpacks it as (row, col).
  4. click the selected tiles at page-space coordinates derived from the live
     ``challenge-view`` bounding box, then click the DOM submit button.

The select / drag-drop challenge paths in hcaptcha-challenger already click
page-space coordinates (via _capture_spatial_mapping), so they work against
the canvas unchanged and are untouched here.
"""

from __future__ import annotations

import itertools
from contextlib import suppress
from pathlib import Path
from typing import List

from loguru import logger
from pydantic import BaseModel, Field

from hcaptcha_challenger.agent.challenger import RoboticArm


class TileSelection(BaseModel):
    """Row-major 3x3 grid selection. 0=top-left ... 8=bottom-right."""

    selected: List[int] = Field(
        default_factory=list,
        description="Row-major indices (0-8) of the grid cells that satisfy the challenge",
    )


# Grid geometry measured from a 500x470 div.challenge-view screenshot
# (header on top, 3x3 tile grid below). Scaled by the live element size.
GRID_REF_WIDTH = 500.0
GRID_REF_HEIGHT = 470.0
ROW_CENTERS = (191.5, 293.0, 396.0)
COL_CENTERS = (150.0, 253.0, 355.0)
TILE_HALF = 44.0


class CanvasRoboticArm(RoboticArm):
    """RoboticArm whose binary 9-grid challenge clicks canvas-rendered tiles."""

    async def challenge_image_label_binary(self):
        frame_challenge = await self.get_challenge_frame_locator()

        # If the web client ever falls back to DOM tiles, use the stock path.
        with suppress(Exception):
            task_count = await frame_challenge.locator("//div[@class='task']").count()
            if isinstance(task_count, int) and task_count == 9:
                return await super().challenge_image_label_binary()

        crumb_count = await self.check_crumb_count()
        cache_key = self.config.create_cache_key(self.captcha_payload)

        for cid in range(crumb_count):
            await self._wait_for_all_loaders_complete()

            challenge_view = frame_challenge.locator("//div[@class='challenge-view']")
            screenshot_path = cache_key.joinpath(f"{cache_key.name}_{cid}_challenge_view.png")
            screenshot_path.parent.mkdir(parents=True, exist_ok=True)
            await challenge_view.screenshot(type="png", path=str(screenshot_path))

            bbox = await challenge_view.bounding_box()
            if bbox is None:
                logger.warning("challenge-view bounding box unavailable; skipping crumb")
                continue

            tile_paths = self._crop_grid_tiles(screenshot_path, cache_key, cid)
            prompt = await self._resolve_challenge_prompt(frame_challenge)
            selected = await self._select_tiles(tile_paths, prompt)

            logger.debug(
                f"[{cid + 1}/{crumb_count}] canvas binary selection: {selected} (prompt={prompt!r})"
            )

            click_points = self._tile_click_points(bbox)
            clicked = 0
            for idx in selected:
                if 0 <= idx < 9:
                    x, y = click_points[idx]
                    await self.page.mouse.click(x, y, delay=120)
                    await self.page.wait_for_timeout(250)
                    clicked += 1
            if clicked == 0:
                # Mirror the stock fallback: commit to the first tile.
                x, y = click_points[0]
                await self.page.mouse.click(x, y, delay=120)

            with suppress(Exception):
                submit_btn = frame_challenge.locator("//div[contains(@class,'button-submit')]")
                await self.click_by_mouse(submit_btn)

            await self.page.wait_for_timeout(400)

    async def _resolve_challenge_prompt(self, frame_challenge) -> str:
        if self.captcha_payload:
            with suppress(Exception):
                question = self.captcha_payload.get_requester_question()
                if question:
                    return question
        if self._challenge_prompt:
            return self._challenge_prompt
        with suppress(Exception):
            header = frame_challenge.locator("//div[@class='challenge-header']")
            text = await header.inner_text(timeout=2000)
            return " ".join(text.split())
        return ""

    def _tile_click_points(self, bbox) -> List[tuple]:
        """Page-space centers of the 9 grid tiles, row-major index 0-8."""
        width = bbox["width"]
        height = bbox["height"]
        points: List[tuple] = []
        for row, col in itertools.product(ROW_CENTERS, COL_CENTERS):
            x = bbox["x"] + (col / GRID_REF_WIDTH) * width
            y = bbox["y"] + (row / GRID_REF_HEIGHT) * height
            points.append((x, y))
        return points

    def _crop_grid_tiles(self, screenshot_path: Path, cache_key: Path, cid: int) -> List[Path]:
        from PIL import Image

        im = Image.open(screenshot_path).convert("RGB")
        w, h = im.size
        sx, sy = w / GRID_REF_WIDTH, h / GRID_REF_HEIGHT

        tiles_dir = cache_key.joinpath(f"{cache_key.name}_{cid}_tiles")
        tiles_dir.mkdir(parents=True, exist_ok=True)

        paths: List[Path] = []
        half_x = TILE_HALF * sx
        half_y = TILE_HALF * sy
        for i, (row, col) in enumerate(itertools.product(ROW_CENTERS, COL_CENTERS)):
            cx, cy = col * sx, row * sy
            box = (
                max(0, int(cx - half_x)),
                max(0, int(cy - half_y)),
                min(w, int(cx + half_x)),
                min(h, int(cy + half_y)),
            )
            tile_path = tiles_dir / f"tile_{i}.png"
            im.crop(box).save(tile_path)
            paths.append(tile_path)
        return paths

    async def _select_tiles(self, tile_paths: List[Path], prompt: str) -> List[int]:
        from abom81.openai_provider import OpenAIChatProvider

        provider = OpenAIChatProvider()
        if not provider.configured:
            raise RuntimeError(
                "hcaptcha canvas solver needs an LLM backend: "
                "set ABOM81_OPENAI_API_KEY (or the Keychain SecretBridge id)"
            )

        user_prompt = (
            f"Challenge: {prompt or 'solve the grid challenge'}. "
            "The 9 images are grid cells in row-major order, indices 0-8: "
            "0=top-left,1=top-middle,2=top-right,3=mid-left,4=center,5=mid-right,"
            "6=bottom-left,7=bottom-middle,8=bottom-right. "
            "Return the indices of the cells that satisfy the challenge."
        )
        description = (
            "Select the grid cells that satisfy the challenge prompt. "
            "Use the integer indices described in the user prompt (0-8, row-major). "
            "Return JSON with key 'selected' containing a list of those integers."
        )
        result: TileSelection = await provider.generate_with_images(
            images=tile_paths,
            user_prompt=user_prompt,
            description=description,
            response_schema=TileSelection,
        )
        return list(result.selected)
