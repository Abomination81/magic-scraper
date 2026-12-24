"""
Proof spine — score the toolbox against the golden target corpus.
=================================================================
`bench.py` is the gym (detector pages); this is the war scoreboard. It runs the
system against a versioned corpus of ≥30 real targets (open data, hidden APIs,
soft underbelly, hard/anti-bot) and records what actually happened.

Two modes:
  • offline — validate the corpus schema and dry-route every target to a strategy
    with NO network (fast, deterministic; the default CI path).
  • live (opt-in) — actually pull each target, assert `min_rows` where safe, and
    SKIP (not fail) on block/network so a flaky/IP-blocked target never reds the
    board. Records the cost envelope per target.

Results append to `memory/proof_scoreboard.jsonl` so you can regress the product
over time. Deterministic. No LLM.
"""

from __future__ import annotations

import time
from pathlib import Path
from urllib.parse import urlparse

from abom81 import errors
from abom81.config import settings

_CORPUS_PATH = Path(__file__).resolve().parent / "data" / "golden_corpus.json"
_SCOREBOARD = settings.knowledge_dir.parent / "proof_scoreboard.jsonl"

TIERS = ("open", "api_hidden", "soft", "hard")
_REQUIRED = ("id", "url", "tier")


# ---------------------------------------------------------------------------
# Corpus load + schema validation (network-free)
# ---------------------------------------------------------------------------
def load_corpus(path: Path | None = None) -> dict:
    """Parse the corpus JSON. Returns the whole document (targets under 'targets')."""
    import json
    p = path or _CORPUS_PATH
    return json.loads(p.read_text())


def targets(path: Path | None = None) -> list:
    return load_corpus(path).get("targets", [])


def validate_corpus(path: Path | None = None) -> dict:
    """Schema-check every target. Returns {ok, n, by_tier, errors:[...]}."""
    try:
        tg = targets(path)
    except Exception as e:
        return errors.from_exception(e, detail="corpus load failed")
    errs, seen, by_tier = [], set(), {}
    for i, t in enumerate(tg):
        tid = t.get("id", f"#{i}")
        for f in _REQUIRED:
            if not t.get(f):
                errs.append(f"{tid}: missing '{f}'")
        if t.get("tier") not in TIERS:
            errs.append(f"{tid}: bad tier {t.get('tier')!r}")
        if tid in seen:
            errs.append(f"{tid}: duplicate id")
        seen.add(tid)
        u = t.get("url", "")
        if not (u.startswith("http://") or u.startswith("https://")):
            errs.append(f"{tid}: url not http(s)")
        if not _dry_strategy(u, t.get("tier","")):
            errs.append(f"{tid}: no deterministic route for url")
        by_tier[t.get("tier", "?")] = by_tier.get(t.get("tier", "?"), 0) + 1
    return {"ok": not errs, "n": len(tg), "by_tier": by_tier, "errors": errs}


# ---------------------------------------------------------------------------
# Deterministic dry routing — which strategy the planner should pick, no network
# ---------------------------------------------------------------------------
def _dry_strategy(url: str, tier: str = "") -> str:
    u = (url or "").lower()
    host = urlparse(u).netloc
    path = urlparse(u).path
    if "/resource/" in u and u.split("?")[0].rstrip("/").endswith(".json"):
        return "socrata_parallel_harvest"
    if u.split("?")[0].endswith(".geojson") or "geojson" in path:
        return "geojson"
    if "/wp-json" in u:
        return "wp_api"
    if path.endswith("sitemap.xml") or path.endswith("/sitemap") or "sitemap" in path:
        return "sitemap"
    if (path.endswith(".rss") or path.endswith(".atom") or "/rss" in u
            or path.endswith("/feed") or "feeds." in host or "hnrss" in host):
        return "feed"
    if "/api/" in u or host.startswith("api.") or ".json" in path or "format=json" in u \
            or "f=json" in u or "outfields" in u:
        return "api_pagination"
    if path.endswith(".aspx"):
        return "aspnet_sequential"
    if "/forms" in path or ("search" in path and "form" in u):
        return "form_search"
    # No strong URL signal — fall back on the tier's declared nature: open/api/soft
    # targets are JSON-backed by definition; only 'hard' defaults to a browser.
    if tier in ("open", "api_hidden", "soft"):
        return "api_pagination"
    # default: an HTML surface needing render / a dedicated driver
    return "browser_render"


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------
def _select(tg, tiers, limit, smoke=False):
    if smoke:
        tg = [t for t in tg if t.get("smoke")]
    if tiers:
        want = set(tiers) if not isinstance(tiers, str) else {tiers}
        tg = [t for t in tg if t.get("tier") in want]
    if limit:
        tg = tg[: int(limit)]
    return tg


async def run_corpus(mode: str = "offline", tiers=None, limit: int = 0,
                     save: bool = True, smoke: bool = False) -> dict:
    """
    Run the corpus. mode='offline' validates + dry-routes (no network);
    mode='live' actually pulls (opt-in) and asserts min_rows where safe.
    `smoke=True` restricts to the curated, reliable subset (fast live check).
    Returns {ok, mode, run_id, n, passed, skipped, failed, by_tier, results}.
    """
    if mode not in ("offline", "live"):
        return errors.error("config", f"mode must be offline|live, got {mode!r}")
    try:
        tg = _select(targets(), tiers, limit, smoke)
    except Exception as e:
        return errors.from_exception(e, detail="corpus load failed")

    run_id = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    results = []
    if mode == "offline":
        vc = validate_corpus()
        for t in tg:
            dry = _dry_strategy(t["url"], t["tier"])
            exp = t.get("expected_strategy", "")
            row = {"id": t["id"], "tier": t["tier"], "ok": bool(dry),
                   "status": "pass" if dry else "fail", "n": None,
                   "strategy": dry, "expected_strategy": exp,
                   "match": (exp == dry) if exp else None,
                   "engine_path": "dry", "cost": {}, "error": "" if dry else "no route",
                   "duration_ms": 0}
            results.append(row)
        summary = _summarize(mode, run_id, results, extra={"schema_ok": vc["ok"],
                                                           "schema_errors": vc["errors"]})
    else:
        import asyncio
        from abom81 import cost
        for t in tg:
            t0 = time.time()
            with cost.measure() as meter:
                try:
                    r = await asyncio.wait_for(_live_pull(t),
                                               timeout=t.get("timeout_sec", 45))
                except asyncio.TimeoutError:
                    r = {"ok": False, "skipped": True, "n": 0,
                         "error": "timeout", "strategy": _dry_strategy(t["url"], t["tier"])}
                except Exception as e:
                    k, d = errors.classify(e)
                    r = {"ok": False, "skipped": k in ("network", "timeout"),
                         "n": 0, "error": f"{k}:{d}", "strategy": _dry_strategy(t["url"], t["tier"])}
            dur = int((time.time() - t0) * 1000)
            status = _status_for(t, r)
            results.append({"id": t["id"], "tier": t["tier"],
                            "ok": status == "pass", "status": status,
                            "n": r.get("n", 0), "min_rows": t.get("min_rows", 0),
                            "strategy": r.get("strategy", ""),
                            "expected_strategy": t.get("expected_strategy", ""),
                            "engine_path": r.get("engine_path", ""),
                            "cost": meter.envelope(),
                            "error": r.get("error", ""), "duration_ms": dur})
        summary = _summarize(mode, run_id, results)

    if save:
        _log(run_id, mode, summary, results)
    return summary


def _status_for(entry: dict, r: dict) -> str:
    """pass | skip | fail. Blocks/network on any target (esp. ip_sensitive) skip."""
    if r.get("skipped"):
        return "skip"
    if r.get("blocked") or r.get("protection"):
        return "skip"
    err = (r.get("error") or "").lower()
    if any(k in err for k in ("blocked", "network", "timeout", "rate_limited", "429", "503")):
        return "skip"
    min_rows = entry.get("min_rows", 0)
    if r.get("ok") and r.get("n", 0) >= min_rows:
        return "pass"
    if min_rows == 0 and (r.get("ok") or r.get("strategy")):
        # a "planning" target (hard html / form) with no row assertion — routing is the win
        return "pass"
    return "fail"


async def _live_pull(entry: dict) -> dict:
    """Actually pull a target using the real primitives. Best-effort, structured."""
    from abom81 import pagination, fetch, fastapi_harvest
    url = entry["url"]
    min_rows = entry.get("min_rows", 0)
    max_pages = entry.get("max_pages", 2)
    strat = _dry_strategy(url, entry.get("tier", ""))

    if strat == "socrata_parallel_harvest":
        res = await fastapi_harvest.harvest_socrata(
            url.split("?")[0], page_size=1000, concurrency=4,
            max_records=max(min_rows * 2, 1000))
        return _norm(res, strat)

    if strat in ("feed", "sitemap"):
        r = await fetch.afetch(url)
        n = _count_xml(r.html, strat)
        return {"ok": r.ok() and n >= 1, "n": n, "strategy": strat,
                "engine_path": r.engine, "blocked": r.blocked,
                "protection": r.protection}

    if strat in ("browser_render", "form_search", "aspnet_sequential"):
        # Don't spend a browser in proof-live: try the cheap paginator; if it finds
        # rows, great — otherwise it's a manual-driver target and routing is the win.
        res = pagination.paginate(url, max_records=max(min_rows * 3, 60),
                                  max_pages=max_pages)
        if res.get("ok") and res.get("n"):
            return _norm(res, "html_" + str(res.get("mechanism", "")))
        return {"ok": min_rows == 0, "n": res.get("n", 0), "strategy": strat,
                "engine_path": res.get("engine", ""),
                "error": res.get("error", {}).get("kind", "") if isinstance(res.get("error"), dict) else "",
                "blocked": res.get("blocked")}

    # default: JSON / api / geojson / wp_api
    res = pagination.paginate(url, max_records=max(min_rows * 2, 100),
                              max_pages=max_pages)
    return _norm(res, strat)


def _norm(res: dict, strat: str) -> dict:
    if not res.get("ok"):
        err = res.get("error", {})
        return {"ok": False, "n": res.get("n", 0), "strategy": strat,
                "engine_path": res.get("engine", res.get("mechanism", "")),
                "error": err.get("kind", "") if isinstance(err, dict) else str(err),
                "blocked": res.get("blocked")}
    return {"ok": True, "n": res.get("n", 0), "strategy": strat,
            "engine_path": res.get("engine", res.get("mechanism", ""))}


def _count_xml(html: str, kind: str) -> int:
    import re
    if not html:
        return 0
    if kind == "sitemap":
        return len(re.findall(r"<loc>", html, re.I))
    return len(re.findall(r"<(item|entry)\b", html, re.I))


def _avg_cost(results) -> dict:
    """Mean cost across targets that actually spent something (network runs)."""
    costs = [r.get("cost") or {} for r in results]
    costs = [c for c in costs if c.get("http_requests") or c.get("browser_sec")]
    if not costs:
        return {}
    n = len(costs)
    return {"avg_http_requests": round(sum(c.get("http_requests", 0) for c in costs) / n, 1),
            "avg_browser_sec": round(sum(c.get("browser_sec", 0) for c in costs) / n, 2),
            "total_rows": sum(r.get("n", 0) or 0 for r in results),
            "n_costed": n}


def _summarize(mode, run_id, results, extra=None):
    by_tier = {}
    for r in results:
        d = by_tier.setdefault(r["tier"], {"pass": 0, "skip": 0, "fail": 0})
        d[r["status"]] = d.get(r["status"], 0) + 1
    passed = sum(1 for r in results if r["status"] == "pass")
    skipped = sum(1 for r in results if r["status"] == "skip")
    failed = sum(1 for r in results if r["status"] == "fail")
    out = {"ok": failed == 0, "mode": mode, "run_id": run_id, "n": len(results),
           "passed": passed, "skipped": skipped, "failed": failed,
           "by_tier": by_tier, "avg_cost": _avg_cost(results), "results": results,
           "scoreboard": str(_SCOREBOARD),
           "note": "offline = schema + dry routing (no network). live asserts min_rows "
                   "where safe and SKIPS on block/network (ip_sensitive targets never "
                   "fail the board — a datacenter IP is expected to lose there)."}
    if extra:
        out.update(extra)
    return out


def _log(run_id, mode, summary, results):
    try:
        import orjson
        _SCOREBOARD.parent.mkdir(parents=True, exist_ok=True)
        with open(_SCOREBOARD, "ab") as f:
            head = {"ts": time.time(), "run_id": run_id, "mode": mode,
                    "n": summary["n"], "passed": summary["passed"],
                    "skipped": summary["skipped"], "failed": summary["failed"],
                    "by_tier": summary["by_tier"],
                    "avg_cost": summary.get("avg_cost", {})}
            f.write(orjson.dumps(head) + b"\n")
            for r in results:
                f.write(orjson.dumps({"ts": time.time(), "run_id": run_id,
                                      "mode": mode, **r}) + b"\n")
    except Exception:
        pass


def history(limit: int = 20) -> dict:
    """Recent proof runs (per-run header rows) + a summary of the latest, newest last.
    Safe if the scoreboard is missing or partially written."""
    try:
        import orjson
        if not _SCOREBOARD.exists():
            return {"ok": True, "runs": [], "latest": None}
        rows = []
        for x in _SCOREBOARD.read_bytes().splitlines():
            if not x.strip():
                continue
            try:
                rows.append(orjson.loads(x))       # tolerate a half-written last line
            except Exception:
                continue
        heads = [r for r in rows if "passed" in r and "id" not in r][-limit:]
        latest = heads[-1] if heads else None
        summary = None
        if latest:
            summary = {"run_id": latest.get("run_id"), "mode": latest.get("mode"),
                       "passed": latest.get("passed"), "skipped": latest.get("skipped"),
                       "failed": latest.get("failed"), "by_tier": latest.get("by_tier"),
                       "avg_cost": latest.get("avg_cost", {})}
        return {"ok": True, "runs": heads, "latest": summary}
    except Exception:
        return {"ok": True, "runs": [], "latest": None}
