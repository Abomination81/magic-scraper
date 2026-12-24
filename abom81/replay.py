"""
Replay generator — turn a recorded human session into a standalone scraper.
==========================================================================
Takes an action log recorded by the Chrome extension (navigate / click / fill /
select / submit / waitfor) and emits a self-contained patchright replay scraper
that reproduces the session with human mouse+keystroke behavior (humanize.py is
bundled alongside as _humanize.py so the output stays standalone).

This unlocks interactive sites — ASP.NET postbacks, multi-step search forms,
JS-gated results — that no selector-guessing or single-fetch approach can reach.
Deterministic. No LLM.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from abom81.config import settings


def generate_from_recording(domain: str, actions: list[dict],
                            start_url: str = "", extraction_rule: dict | None = None,
                            next_selector: str = "") -> dict:
    """
    Generate a standalone replay scraper package.

    Args:
        domain:          target domain
        actions:         recorded action log (list of {type, selector, value, ...})
        start_url:       initial URL (else taken from the first navigate action)
        extraction_rule: optional selectorless rule to extract results (else first table)
        next_selector:   optional CSS for a pagination "next" control

    Returns paths + metadata.
    """
    domain = domain.strip().lower()
    safe = domain.replace(".", "_").replace("-", "_").replace("/", "_")
    name = f"{safe}_replay_{datetime.now():%Y%m%d}"
    out_dir = settings.generated_dir / name
    out_dir.mkdir(parents=True, exist_ok=True)

    if not start_url:
        nav = next((a for a in actions if a.get("type") == "navigate"), None)
        start_url = nav.get("url", "") if nav else f"https://{domain}"

    tmpl = (settings.templates_dir / "replay_scraper.py.tmpl").read_text()
    code = (tmpl
            .replace("%%DOMAIN%%", domain)
            .replace("%%GENERATED%%", datetime.now().strftime("%Y-%m-%d %H:%M"))
            .replace("%%FILENAME%%", name)
            .replace("%%START_URL%%", start_url)
            .replace("%%NEXT_SELECTOR%%", next_selector or "")
            .replace("%%ACTIONS_JSON%%", json.dumps(actions, indent=4, default=str))
            .replace("%%RULE_JSON%%", json.dumps(extraction_rule or {}, indent=4, default=str)))
    (out_dir / f"{name}.py").write_text(code)

    # Bundle humanize.py as _humanize.py so the scraper is self-contained
    humanize_src = (Path(__file__).parent / "humanize.py").read_text()
    (out_dir / "_humanize.py").write_text(humanize_src)

    (out_dir / "requirements.txt").write_text(
        "patchright>=1.49.0\nselectolax>=0.3.0\n")
    (out_dir / "README.md").write_text(
        f"# Replay Scraper — {domain}\n\n"
        f"Reproduces a recorded human session ({len(actions)} actions) with human-like\n"
        f"mouse/keystroke behavior, then extracts the results.\n\n"
        f"```bash\npip install -r requirements.txt\n"
        f"python -m patchright install chromium\n"
        f"python {name}.py --test      # headless single run\n"
        f"python {name}.py --headful   # watch it\n```\n")

    return {
        "name": name,
        "directory": str(out_dir),
        "scraper_path": str(out_dir / f"{name}.py"),
        "actions": len(actions),
        "start_url": start_url,
        "files": [p.name for p in sorted(out_dir.iterdir()) if p.is_file()],
        "next_step": f"Install chromium then run: python {name}.py --test",
    }
