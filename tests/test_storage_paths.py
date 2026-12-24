"""Compact server storage with a temporary installation and user profile."""

from importlib.util import module_from_spec, spec_from_file_location
import sys

import pytest

from magic_scraper import keychain_results as store, site_jobs, state_paths


def fresh_store():
    """Re-evaluate the startup path without reloading the shared module."""
    spec = spec_from_file_location(store.__name__, store.__file__)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def install(tmp_path, monkeypatch):
    for name in ("MAGIC_SCRAPER_DATA_DIR", "XDG_DATA_HOME", "LOCALAPPDATA"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    root = tmp_path / "site-packages"
    root.mkdir()
    monkeypatch.setattr(state_paths, "__file__", str(root / "magic_scraper" / "state_paths.py"))
    return root


@pytest.mark.parametrize(
    "platform, variable, location",
    [
        ("darwin", None, "Library/Application Support"),
        ("win32", None, "AppData/Local"),
        ("win32", "LOCALAPPDATA", "custom local"),
        ("linux", None, ".local/share"),
        ("linux", "XDG_DATA_HOME", "custom data"),
    ],
)
def test_installed_data_outside_package(install, tmp_path, monkeypatch, platform, variable, location):
    monkeypatch.setattr(sys, "platform", platform)
    if variable:
        monkeypatch.setenv(variable, str(tmp_path / location))
    expected = tmp_path / location / "magic-scraper"
    assert fresh_store().ROOT == expected / "keychain"
    assert not expected.exists()
    assert not list(install.iterdir())


def test_unrelated_project_and_relative_xdg_do_not_redirect_results(install, tmp_path, monkeypatch):
    (install / "pyproject.toml").write_text('[project]\nname = "unrelated"\n')
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", "relative")
    monkeypatch.chdir(install)
    assert state_paths.data_dir() == tmp_path / ".local/share/magic-scraper"


def test_checkout_keeps_saved_runs_and_allows_override(install, tmp_path, monkeypatch):
    (install / "pyproject.toml").write_text('[project]\nname = "magic-scraper-v3"\n')
    saved = install / ".magic-scraper" / "keychain" / ("a" * 32)
    saved.mkdir(parents=True)
    (saved / "index.json").write_text('{"status":"complete","sections":{}}')
    assert fresh_store().read_saved(saved.name)["status"] == "complete"
    monkeypatch.setenv("MAGIC_SCRAPER_DATA_DIR", "~/custom data")
    assert fresh_store().ROOT == tmp_path / "custom data" / "keychain"
    assert (saved / "index.json").is_file()


async def test_background_collection_and_resume_share_results(install, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MAGIC_SCRAPER_DATA_DIR", "custom data")
    monkeypatch.setattr(store, "ROOT", fresh_store().ROOT)
    assert store.ROOT == tmp_path / "custom data" / "keychain"
    monkeypatch.chdir(install)
    destinations = []

    async def acquire_locally(request, directory):
        destinations.append(directory)
        directory.mkdir(exist_ok=True)
        (directory / "jobs.jsonl").write_text("")
        return {"status": "complete", "artifacts": {}}

    monkeypatch.setattr(site_jobs, "acquire_site", acquire_locally)
    request = site_jobs.collection_request("https://example.invalid/", files=False)
    run_id = site_jobs.launch(request)["run_id"]
    run = tmp_path / "custom data" / "keychain" / run_id
    await site_jobs._active[run_id]
    assert (run / "request.json").is_file()
    assert store.read_saved(run_id)["status"] == "complete"
    assert (await site_jobs.manage(run_id, "resume"))["status"] == "running"
    await site_jobs._active[run_id]
    assert (await site_jobs.manage(run_id, "status"))["status"] == "complete"
    assert destinations == [run / "acquisition"] * 2
    assert not list(install.iterdir())
    monkeypatch.chdir(tmp_path)
    assert fresh_store().read_saved(run_id)["status"] == "complete"


def test_packaged_regression_data_and_missing_file_error(tmp_path):
    from abom81 import proof

    assert proof.validate_corpus()["ok"]
    result = proof.validate_corpus(tmp_path / "missing.json")
    assert not result["ok"] and result["error"]["detail"] == "corpus load failed"


def test_runs_persist_separately_from_installation(install, tmp_path, monkeypatch):
    monkeypatch.setenv("MAGIC_SCRAPER_DATA_DIR", str(tmp_path / "portable"))
    assert state_paths.runs_dir() == tmp_path / "portable" / "runs"
    monkeypatch.delenv("MAGIC_SCRAPER_DATA_DIR")
    (install / "pyproject.toml").write_text('[project]\nname="magic-scraper-v3"')
    assert state_paths.runs_dir() == install / "runs"
