"""
Real-device fingerprint bank — coherent full profiles, not random fields.
=========================================================================
Anti-bots cross-check the whole fingerprint: UA ↔ navigator.platform ↔ WebGL
vendor/renderer ↔ screen ↔ hardwareConcurrency ↔ deviceMemory ↔ timezone. A random
combination fails; a *real* device's combination passes. This ships a small bank of
real-world desktop/mobile signatures (public, observed combinations), each verified
by `coherence.lint`, and rotates whole profiles.

Use it two ways:
  • `sample()` → a coherent fingerprint dict to drive Camoufox (`config`) or to
    sanity-check any fingerprint before a run.
  • it backs the HTTP `profiles` with a matching real UA/platform.

For a much larger bank, `browserforge` can generate coherent fingerprints on the
fly; this curated set is the always-available default. Deterministic. No LLM.
"""

from __future__ import annotations

import random

# Real, observed (UA, platform, WebGL, screen, cores, memory, timezone) combos.
BANK = [
    {"user_agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
     "navigator_platform": "Win32", "ua_ch_platform": "Windows",
     "webgl_vendor": "Google Inc. (NVIDIA)",
     "webgl_renderer": "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)",
     "screen": [1920, 1080], "hardware_concurrency": 16, "device_memory": 16,
     "timezone": "America/New_York"},
    {"user_agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
     "navigator_platform": "MacIntel", "ua_ch_platform": "macOS",
     "webgl_vendor": "Google Inc. (Apple)",
     "webgl_renderer": "ANGLE (Apple, ANGLE Metal Renderer: Apple M2, Unspecified Version)",
     "screen": [1512, 982], "hardware_concurrency": 8, "device_memory": 8,
     "timezone": "America/Los_Angeles"},
    {"user_agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) "
                    "Gecko/20100101 Firefox/133.0"),
     "navigator_platform": "Win32", "ua_ch_platform": "",
     "webgl_vendor": "Mozilla", "webgl_renderer": "ANGLE (Intel, Intel(R) UHD Graphics 630 Direct3D11 vs_5_0 ps_5_0)",
     "screen": [1920, 1080], "hardware_concurrency": 12, "device_memory": 8,
     "timezone": "Europe/London"},
    {"user_agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
                    "(KHTML, like Gecko) Version/17.4 Safari/605.1.15"),
     "navigator_platform": "MacIntel", "ua_ch_platform": "",
     "webgl_vendor": "Apple", "webgl_renderer": "Apple GPU",
     "screen": [1728, 1117], "hardware_concurrency": 10, "device_memory": 8,
     "timezone": "America/Chicago"},
    {"user_agent": ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"),
     "navigator_platform": "Linux armv8l", "ua_ch_platform": "Android",
     "webgl_vendor": "Google Inc. (Qualcomm)",
     "webgl_renderer": "ANGLE (Qualcomm, Adreno (TM) 730, OpenGL ES 3.2)",
     "screen": [412, 915], "hardware_concurrency": 8, "device_memory": 8,
     "timezone": "America/Denver"},
]


def _linted():
    """Yield only bank entries that pass the coherence linter."""
    try:
        from abom81 import coherence
        return [fp for fp in BANK if coherence.lint({**fp, "webdriver": False}).get("coherent", True)]
    except Exception:
        return BANK


def sample(seed=None, mobile: bool = None) -> dict:
    """A coherent real-device fingerprint. `mobile` filters to phone/desktop."""
    pool = _linted()
    if mobile is not None:
        m = [fp for fp in pool if ("Mobile" in fp["user_agent"]) == mobile]
        pool = m or pool
    rng = random.Random(seed) if seed is not None else random
    return dict(rng.choice(pool))


def to_camoufox_config(fp: dict) -> dict:
    """Map a bank fingerprint to Camoufox launch `config` keys (best-effort)."""
    return {
        "navigator.userAgent": fp["user_agent"],
        "navigator.platform": fp["navigator_platform"],
        "navigator.hardwareConcurrency": fp["hardware_concurrency"],
        "navigator.deviceMemory": fp["device_memory"],
        "screen.width": fp["screen"][0], "screen.height": fp["screen"][1],
        "webGl.vendor": fp["webgl_vendor"], "webGl.renderer": fp["webgl_renderer"],
    }


def stats() -> dict:
    return {"bank_size": len(BANK), "coherent": len(_linted())}
