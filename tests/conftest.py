"""
pytest configuration — gate the live-network suite behind an explicit opt-in.
============================================================================
Offline tests (test_core.py) always run. Live tests (test_live.py) hit real
third-party endpoints and only run when you ask:

    pytest --run-live            # run everything including live
    ABOM81_LIVE=1 pytest         # same, via env
    pytest -m live --run-live    # only the live suite

Without the flag the live tests are skipped, so CI stays fast and hermetic.
"""

import os
import pytest


def pytest_addoption(parser):
    parser.addoption("--run-live", action="store_true", default=False,
                     help="run the live-network integration tests")


def pytest_configure(config):
    config.addinivalue_line("markers", "live: hits real third-party endpoints (opt-in)")


def pytest_collection_modifyitems(config, items):
    if config.getoption("--run-live") or os.getenv("ABOM81_LIVE") == "1":
        return
    skip = pytest.mark.skip(reason="live test — pass --run-live or ABOM81_LIVE=1 to run")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def no_real_captcha_solving(monkeypatch):
    """Tests must never spend 2Captcha balance or open a window, whatever this machine is set up with."""
    from abom81.config import settings

    solvers = {k: v for k, v in settings.solvers.items() if not k.startswith("twocaptcha")}
    monkeypatch.setattr(settings, "solvers", solvers)
    monkeypatch.delenv("ABOM81_2CAPTCHA_KEY", raising=False)
    monkeypatch.setenv("ABOM81_CAPTCHA_HUMAN_SECONDS", "0")
