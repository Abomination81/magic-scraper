"""
Configuration — loads config.toml.
===================================
No secrets required for core operation. This tool is driven BY an AI; it does
not call one, so there are no LLM keys here.
"""

from __future__ import annotations

import os
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - 3.10 fallback
    import tomli as tomllib  # type: ignore

# Repo root = parent of abom81/
PROJECT_ROOT = Path(__file__).resolve().parent.parent
_CONFIG_FILE = PROJECT_ROOT / "config.toml"

# Load a local .env (gitignored) so secrets stay out of the repo. Never overrides
# a variable already set in the real environment.
try:
    from dotenv import load_dotenv
    load_dotenv(PROJECT_ROOT / ".env", override=False)
except Exception:
    pass


def _abs(base: Path, p: str) -> Path:
    """Resolve a possibly-relative path against the project root."""
    path = Path(p)
    return path if path.is_absolute() else (base / path).resolve()


@dataclass
class Config:
    # paths
    knowledge_dir: Path
    sessions_dir: Path
    generated_dir: Path
    templates_dir: Path
    # execution
    python: str
    test_record_cap: int
    run_timeout_sec: int
    max_output_mb: int
    # recon
    user_agent: str
    recon_timeout_sec: int
    max_html_bytes: int
    # scraper runtime passthrough (optional)
    scraper_runtime: dict[str, str] = field(default_factory=dict)
    # pacing + proxy defaults for generated scrapers
    pacing: dict = field(default_factory=dict)
    proxy: dict = field(default_factory=dict)
    # anti-bot reactor (all off/direct until configured)
    proxies: dict = field(default_factory=dict)
    solvers: dict = field(default_factory=dict)
    # server
    host: str = "0.0.0.0"
    port: int = 8000

    @classmethod
    def load(cls, config_file: Path | None = None) -> "Config":
        cfg_path = config_file or _CONFIG_FILE
        data: dict[str, Any] = {}
        if cfg_path.exists():
            data = tomllib.loads(cfg_path.read_text())

        paths = data.get("paths", {})
        execu = data.get("execution", {})
        recon = data.get("recon", {})
        runtime = data.get("scraper_runtime", {})
        pacing = data.get("pacing", {})
        proxy = data.get("proxy", {})
        proxies = data.get("proxies", {})
        solvers = data.get("solvers", {})
        server = data.get("server", {})

        # scraper-runtime keys: prefer env var (UPPERCASE) over toml value
        resolved_runtime = {}
        for k, v in runtime.items():
            resolved_runtime[k] = os.getenv(k.upper(), v)

        return cls(
            knowledge_dir=_abs(PROJECT_ROOT, paths.get("knowledge_dir", "memory/knowledge")),
            sessions_dir=_abs(PROJECT_ROOT, paths.get("sessions_dir", "memory/sessions")),
            generated_dir=_abs(PROJECT_ROOT, paths.get("generated_dir", "generated_scrapers")),
            templates_dir=_abs(PROJECT_ROOT, paths.get("templates_dir", "abom81/templates")),
            python=execu.get("python", "python3"),
            test_record_cap=int(execu.get("test_record_cap", 10)),
            run_timeout_sec=int(execu.get("run_timeout_sec", 300)),
            max_output_mb=int(execu.get("max_output_mb", 50)),
            user_agent=recon.get("user_agent", "Mozilla/5.0"),
            recon_timeout_sec=int(recon.get("timeout_sec", 30)),
            max_html_bytes=int(recon.get("max_html_bytes", 2_000_000)),
            scraper_runtime=resolved_runtime,
            pacing=pacing,
            proxy=proxy,
            proxies=proxies,
            solvers=solvers,
            host=server.get("host", "0.0.0.0"),
            port=int(server.get("port", 8000)),
        )


# Singleton
settings = Config.load()
