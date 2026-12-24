"""Public entry points, including offline inspection of failed requests."""

import json
import sys
from unittest.mock import AsyncMock

import pytest

from magic_scraper import __version__, cli, keychain, keychain_results
from magic_scraper.mcp import parse_mcp_args


def test_cli_and_mcp_report_the_package_version(capsys):
    for parse in (cli.parser().parse_args, parse_mcp_args):
        with pytest.raises(SystemExit) as exit_info:
            parse(["--version"])
        assert exit_info.value.code == 0
        assert capsys.readouterr().out.strip() == __version__


def test_cli_can_inspect_a_failed_request_offline(tmp_path, monkeypatch, capsys):
    def run(*arguments, code):
        monkeypatch.setattr(sys, "argv", ["magic-scraper", *arguments])
        with pytest.raises(SystemExit) as exit_info:
            cli.main()
        assert exit_info.value.code == code
        return json.loads(capsys.readouterr().out)

    failure = {"reason": "not_found", "stage": "document", "resource": "gone"}
    fetch = AsyncMock(return_value={"status": "failed", "acquisition_failure": failure})
    monkeypatch.setattr(keychain, "scrape_pages", fetch)
    monkeypatch.setattr(keychain_results, "ROOT", tmp_path)
    result = run("scrape", "https://example.org/gone", "--save-failure", code=2)
    saved = run("read", result["failure_run_id"], "--section", "acquisition_failure", "--verify-full", code=0)
    assert saved["rows"] == [failure]
    fetch.assert_awaited_once()


def test_unconfigured_install_does_not_query_system_keychain(monkeypatch):
    from abom81 import openai_provider

    monkeypatch.delenv("ABOM81_OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ABOM81_SECRET_ID", raising=False)
    monkeypatch.setattr(openai_provider.settings, "solvers", {})
    monkeypatch.setattr(openai_provider, "_keychain_secret", lambda _: pytest.fail("unexpected lookup"))
    assert openai_provider.resolve_openai_key() is None
