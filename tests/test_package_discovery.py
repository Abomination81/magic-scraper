"""Catch subpackages that work in the checkout but are missing from installations."""

from pathlib import Path

from setuptools.config.pyprojecttoml import read_configuration


def test_all_scraper_source_packages_are_distributed():
    root = Path(__file__).resolve().parents[1]
    config = read_configuration(root / "pyproject.toml")["tool"]["setuptools"]
    sources = {
        ".".join(path.parent.relative_to(root).parts)
        for project in ("magic_scraper", "abom81")
        for path in (root / project).rglob("*.py")
    }
    assert sources <= set(config["packages"])
    assert "mcp_server" in config["py-modules"]
