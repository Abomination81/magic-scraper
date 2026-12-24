# ruff: noqa: F811
"""Slow and stale Tableau states must not become verified field-access claims."""

import time
import asyncio
import pytest

from test_access_dialogs import run, add_enrichment_fixture
from test_tableau import tableau_site, SDK  # noqa: F401


def test_context_shutdown_finishes_pending_request_callbacks(tableau_site):
    from magic_scraper.access_spec import AccessDiscoveryRequest
    from magic_scraper.access_tableau import AccessTableauBrowser
    from magic_scraper.discovery import Discovery

    async def scenario():
        policy = AccessDiscoveryRequest(
            url=tableau_site[0] + "/views/Fixture/View",
            browser="chromium",
            allow_private=True,
            respect_robots=False,
            delay=0,
        )
        discovery = Discovery(policy)
        browser = AccessTableauBrowser(discovery, timeout=3, mode="chromium")
        started, finished = asyncio.Event(), asyncio.Event()
        original_route = browser.route

        async def delayed_route(route):
            if route.request.url.endswith("/pending-shutdown"):
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    finished.set()
            else:
                await original_route(route)

        browser.route = delayed_route
        try:
            async with browser:
                await browser.page.evaluate("() => { void fetch('/pending-shutdown').catch(()=>{}); }")
                await asyncio.wait_for(started.wait(), 3)
            assert finished.is_set(), "browser left a request callback running after context shutdown"
        finally:
            await discovery.transport.close()

    asyncio.run(scenario())


def test_slow_parameter_uses_load_budget_not_read_budget(tableau_site, tmp_path):
    base, state = tableau_site

    def delayed(_):
        time.sleep(0.8)
        return {"value": "north"}

    state["metadata_commands"] = {"set-parameter-value": delayed}
    data = run(
        base + "/views/Fixture/View",
        tmp_path / "out",
        timeout=0.4,
        tableau_load_timeout=3,
        tableau_parameters={"Region": "north"},
        discover_dialogs=False,
        probe_enrichment=False,
    )
    assert data["verified_paths"] > 0, data
    phases = [p for run_ in data["passes"] for p in run_["evidence"]["phases"]]
    selection = [p for p in phases if p["command"] == "access_parameters"]
    assert len(selection) == 2 and all(p["seconds"] > 0.4 and p["outcome"] == "ok" for p in selection)


@pytest.mark.parametrize("resume_works", [True, False])
def test_paused_state_must_resume_before_reader(tableau_site, tmp_path, resume_works):
    base, state = tableau_site
    method = """
 automaticUpdatesArePaused=true;
 async resumeAutomaticUpdatesAsync(){await call('set-auto-update-server',{enabled:true});RESUME}
""".replace("RESUME", "this.automaticUpdatesArePaused=false;" if resume_works else "")
    state["metadata_commands"] = {"set-auto-update-server": {}}
    state["sdk"] = SDK.replace(" async connectedCallback(){", method + "\n async connectedCallback(){")
    data = run(base + "/views/Fixture/View", tmp_path / "out", discover_dialogs=False, probe_enrichment=False)
    if resume_works:
        assert data["verified_paths"] > 0, data
        commands = [n for n, _ in state["calls"]]
        assert commands.index("set-auto-update-server") < commands.index("create-summary-data-table-reader")
    else:
        assert not any(p["outcome"] == "observed" for p in data["paths"])
        assert not any(n == "create-summary-data-table-reader" for n, _ in state["calls"])


def test_parameter_drift_during_reader_cannot_verify_data(tableau_site, tmp_path):
    base, state = tableau_site
    state["sdk"] = SDK.replace(
        "return {columns:d.duplicateColumns?",
        "query.parameters.Region='drifted';return {columns:d.duplicateColumns?",
    )
    data = run(
        base + "/views/Fixture/View",
        tmp_path / "out",
        discover_dialogs=False,
        probe_enrichment=False,
        tableau_parameters={"Region": "north"},
    )
    assert not any(p["outcome"] == "observed" for p in data["paths"])
    assert "tableau:parameter_state_drift" in data["deferred"]


def test_parameter_drift_during_domain_cannot_verify_extra_field(tableau_site, tmp_path):
    base, state = tableau_site
    add_enrichment_fixture(state)
    state["sdk"] = state["sdk"].replace(
        "getDomainAsync:async()=>({values:(query.filters.Category?.length?",
        "getDomainAsync:async()=>{query.parameters.Region='drifted';return ({values:(query.filters.Category?.length?",
    )
    state["sdk"] = state["sdk"].replace(
        "['A','B']).map(v=>new Value(v))})}", "['A','B']).map(v=>new Value(v))})}}"
    )
    data = run(
        base + "/views/Fixture/View",
        tmp_path / "out",
        discover_dialogs=False,
        tableau_parameters={"Region": "north"},
    )
    assert not any(
        p["recipe"].get("command") == "access_scoped_domain" and p["outcome"] == "observed"
        for p in data["paths"]
    )
    assert "tableau:parameter_state_drift" in data["deferred"], data


def test_fresh_proof_requires_requested_state_and_retains_read_evidence():
    from magic_scraper.access_paths import make_path, verify_paths

    def path(confirmed):
        return make_path(
            "https://example.com/views/Book/View",
            "tableau",
            "SDK",
            {"parameters": {"State": "California"}, "command": "access_reader"},
            [{"id": "extra", "name": "Extra", "type": "string"}],
            outcome="observed",
            parameter_state_confirmed=confirmed,
            row_count=123456,
            row_count_limited=False,
            probe_rows=1,
        )

    assert verify_paths([path(True)], [path(False)])[0]["verification"] == "not_proven"
    result = verify_paths([path(True)], [path(True)])[0]
    assert result["verification"] == "fresh_context_verified"
    assert result["fresh_read_evidence"] == {
        "parameter_state_confirmed": True,
        "row_count": 123456,
        "row_count_limited": False,
        "probe_rows": 1,
    }
