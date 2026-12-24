"""
Abom81 Scraper — the AI-agnostic scraping toolbox.
==================================================

A deterministic library that an AI agent drives. It NEVER calls an LLM itself;
all reasoning lives in whatever model orchestrates the tools. Every module is
pure and universal — it works the same on any site.

The MCP server (mcp_server.py) exposes this toolbox as tools.
"""

__version__ = "4.1.0"


def _quiet_noisy_loggers():
    """Third-party libs log ERROR on inputs we handle gracefully (trafilatura on
    non-article HTML, whisper progress). Keep our output clean without suppressing
    our own diagnostics. Cheap: only sets levels, imports nothing heavy."""
    import logging
    for name in ("trafilatura", "trafilatura.core", "trafilatura.metadata",
                 "faster_whisper", "httpx", "httpcore", "hpack"):
        logging.getLogger(name).setLevel(logging.WARNING if name.startswith("httpx")
                                         else logging.ERROR + 1)


_quiet_noisy_loggers()
