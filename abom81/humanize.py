"""
Human behavioral modeling — defeat BEHAVIORAL anti-bot (DataDome/Kasada).
========================================================================
Fingerprints get you past TLS/canvas checks; they do NOT get you past systems
that model *how a human moves and types*. Those systems watch mouse dynamics
(curved paths, variable velocity, overshoot-and-correct) and keystroke timing
(log-normal inter-key intervals, digraph patterns, occasional pauses/corrections).

This module synthesizes those human motor signals — the scraping analog of the
cross-domain trick of borrowing dither/jitter models from signal processing:

  • mouse_path()      — Bézier trajectory with velocity profile + overshoot
  • fitts_duration()  — movement time from Fitts's law (distance/target size)
  • type_plan()       — per-keystroke delays (log-normal + digraph + rare typos)

Pure data generators (no browser dep). `apply_*` async helpers drive a Playwright/
patchright/scrapling page with these signals. Deterministic given a seed.
"""

from __future__ import annotations

import math
import random


def _rng(seed=None):
    return random.Random(seed)


# ---------------------------------------------------------------------------
# Real human trajectory bank (optional) — replay recorded paths instead of
# synthesizing them. Load a dataset of real mouse paths (e.g. the CaptchaSolve30k
# format) and mouse_path() will affine-fit a real path onto each start→end vector.
# Falls back to the synthetic Bézier when no bank is loaded. Zero deps.
# ---------------------------------------------------------------------------
_TRAJ_BANK: list[list[tuple]] = []   # each: normalized [(nx, ny, frac_t), ...]


def _extract_points(record) -> list[tuple]:
    """Pull an (x, y, t?) sequence out of one dataset record of varied shape."""
    seq = record
    if isinstance(record, dict):
        for k in ("trajectory", "points", "events", "path", "mouse", "moves"):
            if isinstance(record.get(k), list):
                seq = record[k]
                break
    pts = []
    for i, p in enumerate(seq if isinstance(seq, list) else []):
        if isinstance(p, dict):
            x, y = p.get("x"), p.get("y")
            t = p.get("t", p.get("time", p.get("ts", i)))
        elif isinstance(p, (list, tuple)) and len(p) >= 2:
            x, y = p[0], p[1]
            t = p[2] if len(p) > 2 else i
        else:
            continue
        if x is not None and y is not None:
            pts.append((float(x), float(y), float(t)))
    return pts


def _normalize_path(pts: list[tuple]) -> list[tuple] | None:
    """Translate/rotate/scale a real path to a unit frame: start=(0,0), end≈(1,0)."""
    if len(pts) < 3:
        return None
    x0, y0, t0 = pts[0]
    xe, ye, te = pts[-1]
    dx, dy = xe - x0, ye - y0
    dist = math.hypot(dx, dy)
    if dist < 1:
        return None
    ang = math.atan2(dy, dx)
    ca, sa = math.cos(-ang), math.sin(-ang)
    dur = (te - t0) or 1.0
    norm = []
    for x, y, t in pts:
        rx, ry = x - x0, y - y0
        nx = (rx * ca - ry * sa) / dist
        ny = (rx * sa + ry * ca) / dist
        norm.append((nx, ny, max(0.0, (t - t0) / dur)))
    return norm


def load_trajectories(source) -> int:
    """
    Load real mouse trajectories into the bank from a JSON/JSONL file (or a list of
    records). Each record is a point sequence ([{x,y,t}] or [[x,y,t]]). Returns the
    number loaded. Once loaded, mouse_path() replays these by default.
    """
    global _TRAJ_BANK
    records = source
    if isinstance(source, (str,)):
        import json
        from pathlib import Path
        raw = Path(source).read_text()
        try:
            records = json.loads(raw)
            if isinstance(records, dict):
                records = records.get("data") or records.get("sessions") or [records]
        except json.JSONDecodeError:
            records = [json.loads(line) for line in raw.splitlines() if line.strip()]
    bank = []
    for rec in (records or []):
        norm = _normalize_path(_extract_points(rec))
        if norm:
            bank.append(norm)
    _TRAJ_BANK = bank
    return len(bank)


def trajectory_bank_size() -> int:
    return len(_TRAJ_BANK)


_AUTOLOAD_TRIED = False


def _maybe_autoload():
    """Load optional local data once. The public distribution contains no recordings."""
    global _AUTOLOAD_TRIED
    if _AUTOLOAD_TRIED or _TRAJ_BANK:
        return
    _AUTOLOAD_TRIED = True
    import os
    src = os.getenv("ABOM81_MOUSE_TRAJECTORIES")
    if not src:
        from pathlib import Path
        cand = Path(__file__).parent / "data" / "trajectories.json"
        src = str(cand) if cand.exists() else ""
    if src:
        try:
            load_trajectories(src)
        except Exception:
            pass


def _replay_real_path(start, end, rng, target_width: float) -> list[dict]:
    """Fit a random real trajectory from the bank onto the start→end vector."""
    (x0, y0), (x1, y1) = start, end
    dx, dy = x1 - x0, y1 - y0
    dist = math.hypot(dx, dy) or 1.0
    ang = math.atan2(dy, dx)
    ca, sa = math.cos(ang), math.sin(ang)
    duration = fitts_duration(dist, target_width)
    norm = rng.choice(_TRAJ_BANK)
    pts = []
    for nx, ny, ft in norm:
        # unit frame → world: scale by dist, rotate to the start→end angle, translate
        wx = x0 + (nx * ca - ny * sa) * dist
        wy = y0 + (nx * sa + ny * ca) * dist
        pts.append({"x": round(wx, 1), "y": round(wy, 1), "t": round(ft * duration, 4)})
    pts[-1] = {"x": float(x1), "y": float(y1), "t": pts[-1]["t"]}  # land exactly
    return pts


# ---------------------------------------------------------------------------
# Mouse — Bézier trajectory with human velocity + overshoot
# ---------------------------------------------------------------------------
def _cubic_bezier(p0, p1, p2, p3, t):
    mt = 1 - t
    x = (mt**3)*p0[0] + 3*(mt**2)*t*p1[0] + 3*mt*(t**2)*p2[0] + (t**3)*p3[0]
    y = (mt**3)*p0[1] + 3*(mt**2)*t*p1[1] + 3*mt*(t**2)*p2[1] + (t**3)*p3[1]
    return (x, y)


def fitts_duration(distance: float, target_width: float = 40.0,
                   a: float = 0.08, b: float = 0.10) -> float:
    """Fitts's law movement time (seconds): a + b*log2(1 + distance/width)."""
    distance = max(distance, 1.0)
    return a + b * math.log2(1 + distance / max(target_width, 1.0))


def mouse_path(start, end, seed=None, target_width: float = 40.0,
               real: bool | None = None) -> list[dict]:
    """
    Generate a human-like cursor trajectory from start→end as [{x, y, t}] where t
    is a cumulative delay (seconds).

    If a real-trajectory bank is loaded (load_trajectories) it replays a recorded
    human path affine-fitted to this vector — the strongest signal against
    behavioural anti-bot. Otherwise (or with real=False) it synthesizes a curved
    Bézier path with ease-in/out velocity and an overshoot-then-correct. `real=True`
    forces replay (errors to synthetic if the bank is empty).
    """
    rng = _rng(seed)
    if real is not False:
        _maybe_autoload()
    if (real is None and _TRAJ_BANK) or (real and _TRAJ_BANK):
        return _replay_real_path(start, end, rng, target_width)
    (x0, y0), (x1, y1) = start, end
    dist = math.hypot(x1 - x0, y1 - y0)
    duration = fitts_duration(dist, target_width)
    steps = max(12, min(60, int(dist / 6)))

    # Control points: perpendicular offset gives the arc; magnitude scales w/ dist
    mx, my = (x0 + x1) / 2, (y0 + y1) / 2
    perp = (-(y1 - y0), (x1 - x0))
    plen = math.hypot(*perp) or 1.0
    off = rng.uniform(-0.22, 0.22) * dist
    c1 = (x0 + (mx - x0) * 0.4 + perp[0] / plen * off * 0.6,
          y0 + (my - y0) * 0.4 + perp[1] / plen * off * 0.6)
    c2 = (x1 + (mx - x1) * 0.4 + perp[0] / plen * off * 0.4,
          y1 + (my - y1) * 0.4 + perp[1] / plen * off * 0.4)

    # Overshoot target slightly, then correct
    overshoot = (x1 + rng.uniform(-1, 1) * min(18, dist * 0.06),
                 y1 + rng.uniform(-1, 1) * min(18, dist * 0.06))

    pts = []
    prev_t = 0.0
    for i in range(steps + 1):
        u = i / steps
        # ease-in-out velocity (smootherstep)
        e = u * u * u * (u * (u * 6 - 15) + 10)
        aim = overshoot if u > 0.88 else (x1, y1)
        x, y = _cubic_bezier(start, c1, c2, aim, e)
        # segment time with jitter
        seg = (duration / steps) * rng.uniform(0.6, 1.4)
        prev_t += seg
        pts.append({"x": round(x, 1), "y": round(y, 1), "t": round(prev_t, 4)})
    # final correction to the exact target
    pts.append({"x": float(x1), "y": float(y1), "t": round(prev_t + rng.uniform(0.01, 0.05), 4)})
    return pts


# ---------------------------------------------------------------------------
# Keyboard — log-normal keystroke timing with digraphs, pauses, typos
# ---------------------------------------------------------------------------
def type_plan(text: str, seed=None, wpm: float = 55.0,
              typo_rate: float = 0.02) -> list[dict]:
    """
    Produce a keystroke plan for `text`: a list of {char, delay, backspace?}.
    Models log-normal inter-key intervals, faster same-hand digraphs, slower
    after punctuation/space, and occasional typo → backspace → correction.
    """
    rng = _rng(seed)
    base = 60.0 / (wpm * 5)  # seconds per char at target wpm (5 chars/word)
    plan = []
    for i, ch in enumerate(text):
        # log-normal jitter around the base interval
        delay = base * math.exp(rng.gauss(0, 0.35))
        if ch == " ":
            delay *= rng.uniform(1.2, 1.8)          # word boundary pause
        if i > 0 and text[i-1] in ".,!?;:":
            delay *= rng.uniform(1.3, 2.2)          # think after punctuation
        if rng.random() < 0.04:
            delay += rng.uniform(0.3, 1.1)          # occasional hesitation
        # occasional typo: type a wrong neighbor, then backspace
        if ch.isalpha() and rng.random() < typo_rate:
            wrong = _neighbor_key(ch, rng)
            plan.append({"char": wrong, "delay": round(delay, 4)})
            plan.append({"char": None, "backspace": True,
                         "delay": round(base * rng.uniform(0.8, 1.6), 4)})
            delay = base * rng.uniform(0.6, 1.2)
        plan.append({"char": ch, "delay": round(max(delay, 0.01), 4)})
    return plan


_KEY_NEIGHBORS = {
    "a": "sq", "s": "ad", "d": "sf", "f": "dg", "e": "wr", "r": "et",
    "t": "ry", "o": "ip", "i": "uo", "n": "bm", "m": "n", "l": "k",
}


def _neighbor_key(ch, rng):
    lo = ch.lower()
    opts = _KEY_NEIGHBORS.get(lo)
    if not opts:
        return ch
    n = rng.choice(opts)
    return n.upper() if ch.isupper() else n


# ---------------------------------------------------------------------------
# Behavioural session — the scroll/dwell/read signal behavioural anti-bots score
# ---------------------------------------------------------------------------
def scroll_plan(page_height: int = 4000, viewport: int = 900, seed=None) -> list[dict]:
    """
    A human reading pass down a page: variable-velocity scroll bursts with reading
    dwells (occasionally a scroll back up to re-read), as [{dy, dwell}] where dy is
    a wheel delta and dwell is seconds to pause after. Not a robotic fixed step.
    """
    rng = _rng(seed)
    plan, y = [], 0
    while y < page_height - viewport:
        # a burst of a few wheel ticks (variable speed), then a reading pause
        burst = rng.randint(2, 5)
        for _ in range(burst):
            dy = int(rng.uniform(90, 320))
            plan.append({"dy": dy, "dwell": round(rng.uniform(0.03, 0.12), 3)})
            y += dy
        plan.append({"dy": 0, "dwell": round(rng.uniform(0.4, 1.8), 2)})  # read
        if rng.random() < 0.12:                                          # re-read up
            up = int(rng.uniform(80, 240))
            plan.append({"dy": -up, "dwell": round(rng.uniform(0.3, 0.9), 2)})
            y -= up
    return plan


async def apply_behavior(page, seed=None, budget_s: float = 6.0, eased_cursor: bool = True):
    """
    Drive a human reading session on a Playwright/patchright page: emit
    focus/visibility, move the cursor along a trajectory, then scroll with
    variable velocity and reading dwells. Behavioural signal that matters against
    DataDome / HUMAN / reCAPTCHA-v3. Best-effort; never raises.

    Bounded by `budget_s` wall-clock: anti-bot scripts score in the first few
    seconds, so there's no value (and real cost) in scrolling a whole long page.
    `eased_cursor=True` means the browser already eases cursor travel (Camoufox
    `humanize`), so we emit sparse endpoints and skip our own per-point pacing to
    avoid compounding two easing layers into a multi-second-per-move crawl.
    """
    import asyncio
    loop = asyncio.get_event_loop()
    deadline = loop.time() + max(1.0, budget_s)
    try:
        await page.evaluate(
            "() => { try { window.focus(); document.dispatchEvent(new Event('visibilitychange')); } catch(e){} }")
    except Exception:
        pass
    try:
        # One coarse cursor sweep. With browser-side easing we just drop two
        # endpoints and let the engine interpolate; otherwise fall back to our
        # own interpolated path for engines without built-in easing.
        if eased_cursor:
            try:
                await page.mouse.move(90, 140)
                await page.mouse.move(360, 300)
            except Exception:
                pass
        else:
            await apply_mouse_move(page, (60, 120), (360, 300), seed=seed)

        height = await page.evaluate("() => document.body ? document.body.scrollHeight : 3000")
        for step in scroll_plan(page_height=min(int(height or 3000), 12000), seed=seed):
            if loop.time() >= deadline:
                break
            if step["dy"]:
                await page.mouse.wheel(0, step["dy"])
            if step["dwell"]:
                # never sleep past the deadline
                await asyncio.sleep(max(0.0, min(step["dwell"], deadline - loop.time())))
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Async apply-helpers — drive a Playwright/patchright page
# ---------------------------------------------------------------------------
async def apply_mouse_move(page, start, end, seed=None):
    """Move a Playwright/patchright page's cursor along a human path."""
    import asyncio
    path = mouse_path(start, end, seed=seed)
    last_t = 0.0
    for p in path:
        await page.mouse.move(p["x"], p["y"])
        dt = p["t"] - last_t
        last_t = p["t"]
        if dt > 0:
            await asyncio.sleep(min(dt, 0.2))


async def apply_type(page, selector, text, seed=None):
    """Type `text` into `selector` with human keystroke timing (+ real typos)."""
    import asyncio
    await page.click(selector)
    plan = type_plan(text, seed=seed)
    for step in plan:
        await asyncio.sleep(step["delay"])
        if step.get("backspace"):
            await page.keyboard.press("Backspace")
        elif step.get("char") is not None:
            await page.keyboard.type(step["char"])
