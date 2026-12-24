"""Locate compact server data without creating directories on import."""

import os
from pathlib import Path
import sys
import tomllib


def _is_checkout(root: Path) -> bool:
    # A wheel installed with --target may be next to another project's pyproject.toml.
    try:
        with (root / "pyproject.toml").open("rb") as file:
            project = tomllib.load(file).get("project")
    except (OSError, ValueError):
        return False
    return isinstance(project, dict) and project.get("name") == "magic-scraper-v3"


def data_dir() -> Path:
    if override := os.getenv("MAGIC_SCRAPER_DATA_DIR"):
        return Path(override).expanduser().absolute()

    root = Path(__file__).resolve().parent.parent
    if _is_checkout(root):
        return root / ".magic-scraper"

    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    elif sys.platform == "win32":
        base = Path(os.getenv("LOCALAPPDATA", ""))
        if not base.is_absolute():
            base = Path.home() / "AppData" / "Local"
    else:
        base = Path(os.getenv("XDG_DATA_HOME", ""))
        if not base.is_absolute():
            base = Path.home() / ".local" / "share"
    return base / "magic-scraper"


def runs_dir() -> Path:
    root = Path(__file__).resolve().parent.parent
    if not os.getenv("MAGIC_SCRAPER_DATA_DIR") and _is_checkout(root):
        return root / "runs"
    return data_dir() / "runs"
