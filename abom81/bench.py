"""
Anti-bot measurement — score the stealth stack against the real test pages.
==========================================================================
You can't call yourself best-in-class at evasion without measuring it. This drives
the Camoufox stealth tier through a battery of public bot/fingerprint detection
pages and, for each, records:

  • the browser's own leak self-audit (webdriver, plugins, languages, CDP tells)
    and fingerprint coherence,
  • the page's own verdict where it exposes one (headless yes/no, trust score,
    "robot detected", red failure cells), and
  • a screenshot saved to disk for manual review — the honest ground truth.

Results append to a timestamped JSONL scoreboard so you can regress the stack over
time and catch a change that made it MORE detectable. Honest: IP-reputation pages
(and anything Cloudflare-fronted) are also gated by the exit IP, which a datacenter
IP fails regardless of fingerprint — those rows are flagged.

Requires the `browsers` extra. No LLM.
"""

from __future__ import annotations

import asyncio
import re
import time

from abom81 import errors
from abom81.config import settings

_SCOREBOARD = settings.knowledge_dir.parent / "bench_scoreboard.jsonl"
_SHOTS = settings.knowledge_dir.parent / "bench_shots"

# The battery. Each: verdict extractors (regex → label) applied to page text, plus
# whether the page is also IP-gated (so a datacenter-IP failure isn't a fingerprint
# failure). `wait` gives client-side scoring JS time to run.
TEST_PAGES = [
    {"name": "sannysoft", "url": "https://bot.sannysoft.com/", "wait": 4000, "ip_gated": False},
    {"name": "areyouheadless", "url": "https://arh.antoinevastel.com/bots/areyouheadless",
     "wait": 3000, "ip_gated": False},
    {"name": "rebrowser", "url": "https://bot-detector.rebrowser.net/", "wait": 6000,
     "ip_gated": False},
    {"name": "browserscan", "url": "https://www.browserscan.net/bot-detection", "wait": 6000,
     "ip_gated": False},
    {"name": "pixelscan", "url": "https://pixelscan.net/", "wait": 7000, "ip_gated": True},
    {"name": "iphey", "url": "https://iphey.com/", "wait": 6000, "ip_gated": True},
    {"name": "creepjs", "url": "https://abrahamjuliot.github.io/creepjs/", "wait": 6000,
     "ip_gated": False},
    {"name": "cloudflare_nowsecure", "url": "https://nowsecure.nl/", "wait": 4500, "ip_gated": True},
]

# Read the verdict from structured DOM, never from prose. Prose scanning matched
# benign copy ("No leak detected", the word "suspicious" in an FAQ) and produced
# false verdicts. This returns machine-readable signals per page: rebrowser's own
# JSON ratings, sannysoft's computed red/green cell backgrounds, and — for the
# headline-verdict sites — only the text of short heading/result elements.
_SIGNAL_JS = r"""
(name) => {
  const out = {heads: []};
  const T = (el) => (el && el.innerText ? el.innerText.trim() : '');
  if (name === 'rebrowser') {
    // rebrowser exposes its results as a JSON array of {type, rating}. The exact
    // element id/timing varies, so find any node whose text parses as that array.
    let arr = null;
    const el = document.getElementById('detections-json');
    const cands = el ? [el] : Array.prototype.slice.call(
      document.querySelectorAll('pre, code, textarea, div'));
    for (const c of cands) {
      const tx = (c.textContent || '').trim();
      if (tx.startsWith('[') && tx.indexOf('rating') !== -1) {
        try {
          const p = JSON.parse(tx);
          if (Array.isArray(p) && p.length && ('rating' in p[0])) { arr = p; break; }
        } catch (e) {}
      }
    }
    if (arr) {
      const bad = arr.filter(d => (d.rating || 0) > 0).map(d => d.type);
      out.failed_tests = bad;
      out.tests_run = arr.length;
      out.verdict = bad.length ? 'detected' : 'clean';
    }
    return out;
  }
  if (name === 'sannysoft') {
    // sannysoft colours cells with off-primary shades (red ~rgb(244,81,89),
    // green ~rgb(200,216,109)), not pure rgb(255,0,0)/(0,255,0). Classify by band.
    let red = 0, green = 0; const red_labels = [], benign_red = [];
    document.querySelectorAll('td, .result').forEach(td => {
      const m = getComputedStyle(td).backgroundColor.match(
        /rgba?\((\d+),\s*(\d+),\s*(\d+)/);
      if (!m) return;
      const r = +m[1], g = +m[2], b = +m[3];
      if (r > 180 && g < 130 && b < 140) {
        const row = td.closest('tr');
        const label = row && row.cells && row.cells[0] ? row.cells[0].innerText.trim() : '';
        // "Chrome (New/Old)" probe window.chrome, which Firefox legitimately
        // lacks — red for any real Firefox user, not an automation tell. Our
        // stealth engine is Firefox (Camoufox), so treat those as benign.
        if (/chrome/i.test(label)) { benign_red.push(label.slice(0, 40)); }
        else { red++; if (label) red_labels.push(label.slice(0, 40)); }
      } else if (g > 150 && r < 235 && b < 170 && g >= r - 40) green++;
    });
    out.red_cells = red; out.green_cells = green;
    out.red_labels = red_labels; out.benign_red = benign_red;
    out.verdict = red > 0 ? 'red_cells' : 'clean';
    return out;
  }
  // Headline-verdict pages: collect only short heading/result element text so the
  // verdict regex can't match explanatory paragraphs or FAQ copy.
  const sel = 'h1,h2,h3,[class*="trust"],[class*="result"],[class*="verdict"],[class*="status"],[class*="score"]';
  document.querySelectorAll(sel).forEach(el => {
    const t = T(el);
    if (t && t.length < 140) out.heads.push(t.toLowerCase());
  });
  return out;
}
"""

# Ordered (negative-first) verdict rules per page, matched ONLY against heading text.
_HEAD_RULES = {
    "areyouheadless": [("you are not chrome headless", "not_headless"),
                       ("you are chrome headless", "headless")],
    "browserscan":    [("robot", "robot"), ("normal", "normal"), ("human", "human")],
    "pixelscan":      [("do not look like a bot", "no_bot"),
                       ("look like a bot", "bot"),
                       ("inconsistent", "inconsistent"), ("consistent", "consistent")],
    "iphey":          [("suspicious", "suspicious"), ("trustworthy", "trustworthy")],
}
_GOOD_VERDICTS = {"clean", "not_headless", "normal", "human", "no_bot",
                  "consistent", "trustworthy"}
_BAD_VERDICTS = {"detected", "red_cells", "headless", "robot", "bot",
                 "inconsistent", "suspicious"}


def _derive_signals(name: str, raw: dict, page_text: str) -> dict:
    """Turn the JS signal blob + page text into {verdict, ...structured}."""
    raw = raw or {}
    out = {k: v for k, v in raw.items() if k != "heads"}
    heads = " || ".join(raw.get("heads", []))
    if name in _HEAD_RULES and "verdict" not in out:
        for needle, label in _HEAD_RULES[name]:
            if needle in heads:
                out["verdict"] = label
                break
    # areyouheadless renders its verdict in a JS-guarded element and rebrowser
    # populates its results JSON in a node not reachable via inner_text within the
    # settle window — neither is reliably machine-extractable. For those pages the
    # leak audit (clean + coherent, below) plus the saved screenshot are the
    # authoritative signal, and the score falls back to the coherence baseline.
    if name == "creepjs":
        m = re.search(r"trust score[^0-9]*([0-9]{1,3})\s*%", (page_text or "").lower())
        if m:
            out["trust_score"] = int(m.group(1))
        lm = re.search(r"([0-9]+)\s*lies", (page_text or "").lower())
        if lm:
            out["lies"] = int(lm.group(1))
    if name == "cloudflare_nowsecure":
        low = (page_text or "").lower()
        # if we still see the interstitial, we didn't clear it
        out["verdict"] = "challenge" if ("just a moment" in low or "verifying" in low) \
            else "cleared"
    return out


def _score(leaks: dict, signals: dict) -> int:
    base = leaks.get("coherence_score") or (72 if leaks.get("coherent") else 42)
    if not leaks.get("clean"):
        base -= 25
    red = signals.get("red_cells")
    if isinstance(red, int) and red:
        base -= min(45, 7 * red)
    verdict = signals.get("verdict", "")
    if verdict in _GOOD_VERDICTS:
        base += 12
    elif verdict in _BAD_VERDICTS:
        base = min(base, 38)          # a real detection caps the score, hard
    if verdict == "cleared":
        base += 12                     # got past the Cloudflare interstitial
    ts = signals.get("trust_score")
    if isinstance(ts, int):
        base = int((base + ts) / 2)    # blend CreepJS trust score in
    return max(0, min(100, int(base)))


async def benchmark(targets=None, save: bool = True, screenshots: bool = True) -> dict:
    """
    Drive the stealth stack through the detection battery. Returns {ok, average,
    results:[{name, url, score, leak_clean, coherent, verdicts, screenshot, ip_gated}],
    scoreboard, shots_dir}. Screenshots are saved for manual review.
    """
    from abom81 import stealth
    if not stealth.available():
        return errors.error("dependency", "camoufox not installed (browsers extra)")

    pages = targets or TEST_PAGES
    # normalise a caller-supplied list of URL strings
    pages = [p if isinstance(p, dict) else {"name": _slug(p), "url": p, "wait": 4000,
                                            "ip_gated": None} for p in pages]
    # Per-run screenshot dir so every scored board keeps its own evidence — an
    # average is only auditable if you can still see the shots it was scored from.
    run_id = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    shots_dir = _SHOTS / run_id
    if screenshots:
        shots_dir.mkdir(parents=True, exist_ok=True)

    results = []
    for spec in pages:
        # One fresh browser per page. Heavy fingerprinting pages (creepjs) and
        # broken third-party JS (nowsecure) can hard-close Firefox; isolating each
        # page means one crash can't wipe the rest of the battery. A single retry
        # absorbs the occasional transient launch/load stall on a heavy page.
        res = None
        for attempt in (1, 2):
            try:
                res = await asyncio.wait_for(
                    _run_one(spec, screenshots, shots_dir), timeout=75)
                break
            except asyncio.TimeoutError:
                res = {"name": spec["name"], "url": spec["url"], "score": None,
                       "error": f"page timeout (75s, attempt {attempt})"}
            except Exception as e:
                res = {"name": spec["name"], "url": spec["url"], "score": None,
                       "error": str(e)[:120]}
                break
        results.append(res)

    scored = [r["score"] for r in results if isinstance(r.get("score"), int)]
    avg = round(sum(scored) / len(scored), 1) if scored else None
    if save and scored:
        _log(avg, results, run_id, str(shots_dir) if screenshots else "")
    return {"ok": True, "average_score": avg, "n_pages": len(results),
            "n_scored": len(scored), "run_id": run_id,
            "results": results, "shots_dir": str(shots_dir) if screenshots else None,
            "note": "Higher = stealthier (0-100). score=null means the page did not "
                    "genuinely load (HTTP error / empty body / challenge-only) and is "
                    "excluded from the average. Rows with ip_gated=True are also "
                    "limited by the exit IP — a datacenter IP fails those regardless "
                    "of fingerprint. Screenshots for this run are in shots_dir."}


async def _run_one(spec, screenshots, shots_dir) -> dict:
    from camoufox.async_api import AsyncCamoufox
    from abom81.stealth import _LEAK_JS, _await_challenge_clear, _CHALLENGE_MARKERS
    from abom81 import humanize
    name, url = spec["name"], spec["url"]
    # humanize as a float so Firefox gets a real `humanize:maxTime` double instead
    # of flooding config errors (and so its cursor easing actually runs).
    async with AsyncCamoufox(headless=True, humanize=1.5, block_images=False) as browser:
        try:
            ctx = await browser.new_context(no_viewport=True)
            page = await ctx.new_page()
            status = None
            try:
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                status = resp.status if resp else None
            except Exception:
                pass
            cleared = None
            try:
                cleared = await _await_challenge_clear(page, timeout_ms=12000)
            except Exception:
                pass
            await page.wait_for_timeout(spec.get("wait", 4000))
            try:
                await humanize.apply_behavior(page, eased_cursor=True)
            except Exception:
                pass
            text = ""
            try:
                text = await page.inner_text("body", timeout=5000)
            except Exception:
                try:
                    text = await page.content()
                except Exception:
                    pass
            try:
                raw = await page.evaluate(_LEAK_JS)
            except Exception:
                raw = {}
            leaks = _leaks_from(raw)
            try:
                sig_raw = await page.evaluate(_SIGNAL_JS, name)
            except Exception:
                sig_raw = {}
            signals = _derive_signals(name, sig_raw, text)
            # A page that never really loaded must not earn a score off the leak
            # audit's coherence baseline. Force null on HTTP errors, empty bodies,
            # and challenge-only HTML so a non-load can't inflate the average.
            invalid = _load_failure(status, text, _CHALLENGE_MARKERS)
            # Screenshot always — even failed loads — so every row is auditable.
            shot = ""
            if screenshots:
                shot = str(shots_dir / f"{name}.png")
                try:
                    # full_page on very tall pages (creepjs) can block for many
                    # seconds; bound it and fall back to a viewport shot.
                    await asyncio.wait_for(
                        page.screenshot(path=shot, full_page=True), timeout=15)
                except Exception:
                    try:
                        await asyncio.wait_for(
                            page.screenshot(path=shot, full_page=False), timeout=8)
                    except Exception:
                        shot = ""
            try:
                await ctx.close()
            except Exception:
                pass
            row = {"name": name, "url": url, "ip_gated": spec.get("ip_gated"),
                   "http_status": status, "cleared": cleared,
                   "score": None if invalid else _score(leaks, signals),
                   "leak_clean": leaks.get("clean"), "coherent": leaks.get("coherent"),
                   "automation_tells": leaks.get("tells", []), "signals": signals,
                   "screenshot": shot}
            if invalid:
                row["error"] = invalid
            return row
        except Exception as e:
            return {"name": name, "url": url, "score": None, "error": str(e)[:120]}


def _load_failure(status, text: str, challenge_markers) -> str:
    """Return a reason string if the page didn't genuinely load (→ score null),
    else ''. Guards the average against HTTP errors, empty bodies, and pages
    still sitting on a bot-challenge interstitial."""
    if status is not None and status >= 400:
        return f"http {status}"
    body = (text or "").strip()
    if len(body) < 200:
        return f"empty body ({len(body)} chars)"
    low = body.lower()
    if any(m in low for m in challenge_markers):
        return "challenge-only html"
    return ""


def _leaks_from(raw: dict) -> dict:
    tells = [k for k in ("webdriver", "headless_ua", "no_plugins", "no_languages", "cdc")
             if raw.get(k)]
    fp = {"user_agent": raw.get("ua", ""), "navigator_platform": raw.get("platform", ""),
          "webgl_renderer": raw.get("webgl", ""), "webdriver": raw.get("webdriver", False),
          "hardware_concurrency": raw.get("hardwareConcurrency"),
          "device_memory": raw.get("deviceMemory")}
    coh = None
    try:
        from abom81 import coherence
        coh = coherence.lint(fp)
    except Exception:
        pass
    return {"clean": not tells, "tells": tells,
            "coherent": (coh or {}).get("coherent"),
            "coherence_score": (coh or {}).get("score")}


def _log(avg, results, run_id="", shots_dir=""):
    try:
        import orjson
        _SCOREBOARD.parent.mkdir(parents=True, exist_ok=True)
        row = {"ts": time.time(), "run_id": run_id, "average": avg,
               "shots_dir": shots_dir,
               "per_page": {r["name"]: r.get("score") for r in results}}
        with open(_SCOREBOARD, "ab") as f:
            f.write(orjson.dumps(row) + b"\n")
    except Exception:
        pass


def _slug(u):
    return re.sub(r"[^a-z0-9]+", "_", u.lower())[:30].strip("_")


def history(limit: int = 20) -> dict:
    try:
        import orjson
        if not _SCOREBOARD.exists():
            return {"runs": []}
        lines = _SCOREBOARD.read_bytes().splitlines()[-limit:]
        return {"runs": [orjson.loads(x) for x in lines if x.strip()]}
    except Exception:
        return {"runs": []}
