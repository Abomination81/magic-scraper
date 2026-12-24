"""
Executor — actually runs & validates generated scrapers.
========================================================
This is the piece the original design was missing: it closes the loop from
"we generated a scraper" to "we KNOW it works because it produced rows."

Runs a generated scraper as an isolated subprocess with `--emit-json`, enforces
a timeout, parses the structured result, and (optionally) records the outcome
back into memory so the learn/heal loop improves over time.

No LLM. The driving AI decides what to do with the results.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Optional

from abom81.config import settings
from abom81.memory import MemoryStore


def _find_scraper(scraper: str) -> Optional[Path]:
    """Resolve a scraper reference: absolute path, dir name, or bare name."""
    p = Path(scraper)
    if p.is_file():
        return p
    # A directory under generated_scrapers?
    cand = settings.generated_dir / scraper
    if cand.is_dir():
        pys = list(cand.glob("*.py"))
        if pys:
            return pys[0]
    if cand.is_file():
        return cand
    # Search by stem across generated_scrapers
    matches = list(settings.generated_dir.glob(f"**/{scraper}*.py"))
    return matches[0] if matches else None


def run_scraper(
    scraper: str,
    test: bool = True,
    limit: int = 0,
    python: Optional[str] = None,
    record_to: Optional[MemoryStore] = None,
    domain: Optional[str] = None,
    strategy: Optional[str] = None,
    engine: str = "",
    pacing: str = "",
) -> dict:
    """
    Execute a generated scraper and return structured results.

    Args:
        scraper:  path / directory / name of the generated scraper
        test:     run with --test (small record cap) — default True for safety
        limit:    explicit record cap (overrides test if > 0)
        python:   interpreter to use (defaults to config, falls back to current)
        record_to / domain / strategy: if provided, record the run outcome to memory

    Returns:
        {
          ok, count, fields, sample, errors, elapsed_sec,
          scraper_path, returncode, timed_out, stderr_tail
        }
    """
    path = _find_scraper(scraper)
    if not path:
        return {"ok": False, "error": f"Scraper not found: {scraper}",
                "count": 0, "errors": [f"not found: {scraper}"]}

    # Default to the interpreter running Abom81 Scraper (its venv has all the
    # installed engines), NOT a bare system python. An explicit `python` arg or
    # a non-default config value still wins — e.g. to run a scraper in its own venv.
    interp = python or (settings.python if settings.python not in ("", "python3") else None) or sys.executable
    cmd = [interp, str(path.name), "--emit-json", "--reset"]
    if limit and limit > 0:
        cmd += ["--limit", str(limit)]
    elif test:
        cmd += ["--test"]
    if engine:
        cmd += ["--engine", engine]
    if pacing:
        cmd += ["--pacing", pacing]

    timed_out = False
    stdout, stderr = "", ""
    returncode = None
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(path.parent),
            capture_output=True,
            text=True,
            timeout=settings.run_timeout_sec,
        )
        stdout, stderr, returncode = proc.stdout, proc.stderr, proc.returncode
    except subprocess.TimeoutExpired as e:
        timed_out = True
        stdout = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
        stderr = e.stderr.decode() if isinstance(e.stderr, bytes) else (e.stderr or "")

    # Parse the emitted JSON (last JSON line of stdout)
    payload = _parse_emit(stdout)
    stderr_tail = "\n".join((stderr or "").strip().splitlines()[-8:])

    if payload is None:
        result = {
            "ok": False,
            "count": 0,
            "fields": [],
            "sample": [],
            "errors": [f"scraper produced no parseable output (returncode={returncode}, timed_out={timed_out})"],
            "elapsed_sec": None,
            "scraper_path": str(path),
            "returncode": returncode,
            "timed_out": timed_out,
            "stderr_tail": stderr_tail,
        }
    else:
        count = payload.get("count", 0)
        errors = payload.get("errors", [])
        result = {
            "ok": count > 0 and not timed_out,
            "count": count,
            "fields": payload.get("fields", []),
            "sample": payload.get("sample", [])[:10],
            "errors": errors,
            "elapsed_sec": payload.get("elapsed_sec"),
            "scraper_path": str(path),
            "returncode": returncode,
            "timed_out": timed_out,
            "stderr_tail": stderr_tail,
        }

    # Prefer the engine the scraper ACTUALLY used (it may have fallen back if the
    # requested engine's package wasn't installed).
    actual = (payload or {}).get("engine") if payload else None
    result["engine"] = actual or engine or "auto"
    result["engine_requested"] = engine or "auto"

    # Record outcome into memory (learn loop)
    if record_to is not None and domain:
        site = record_to.get_or_create_site(domain)
        strat = strategy or "generated_scraper"
        site.record_attempt(strat, result["ok"], {"count": result["count"]})
        if result["ok"]:
            site.has_scraper = True
            site.scraper_path = str(path)
            site.scraper_version += 1
        record_to.save_sync()
        result["recorded"] = True

    return result


def _parse_emit(stdout: str) -> Optional[dict]:
    """Find the emitted result JSON among stdout lines."""
    if not stdout:
        return None
    for line in reversed(stdout.strip().splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                obj = json.loads(line)
                if "count" in obj:
                    return obj
            except Exception:
                continue
    return None
