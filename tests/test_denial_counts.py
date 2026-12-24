"""Access reporting must count a denied product and a failed rules check only once."""

import httpx
import pytest

from magic_scraper import keychain_results, page_batch
from magic_scraper.keychain import read_result, scrape_batch
from magic_scraper.transport import classify
from test_acquisition_failure import read


@pytest.mark.parametrize("tag", ["template", "script", "pre", "code", "textarea", "title", "style", "xmp"])
def test_only_an_actual_denial_frame_counts(tag):
    frame = '<iframe title="error">Request unsuccessful. Incapsula incident ID: 123-456</iframe>'
    for quoted in (f"<{tag}>{frame}</{tag}>", f"<!-- {frame} -->"):
        assert classify(200, quoted, "text/html") == "accessible"
        assert classify(403, quoted, "text/html") == "forbidden"
        assert classify(200, quoted + frame, "text/html") == "forbidden"


async def test_saved_batch_distinguishes_denials_challenges_and_no_headers(tmp_path, monkeypatch):
    monkeypatch.setattr(keychain_results, "ROOT", tmp_path / "runs")
    denied = "<iframe>Request unsuccessful. Incapsula incident ID: 12345</iframe>"
    results = []
    for i, response in enumerate(
        [
            httpx.Response(403),
            httpx.Response(403),
            httpx.Response(200, html=denied),
            httpx.Response(403, headers={"cf-mitigated": "challenge"}),
            httpx.Response(404),
        ]
    ):

        def serve(request):
            if i and request.url.path == "/robots.txt":
                return httpx.Response(404)
            return response

        results.append(await read(serve))

    def timeout(request):
        raise httpx.ReadTimeout("sensitive detail")

    stalled = await read(timeout)
    assert stalled["acquisition_failure"]["rules"]["error"] == "ReadTimeout"
    assert "sensitive detail" not in str(stalled["acquisition_failure"])
    results.append(stalled)

    async def replay(request, **options):
        return results[int(request.url.rsplit("/", 1)[1])]

    monkeypatch.setattr(page_batch, "scrape_pages", replay)
    urls = [f"https://shop{i}.test/product/{i}" for i in range(len(results))]
    batch = await scrape_batch(urls=urls, render="off")
    issues = batch["acquisition_issues"]
    assert issues["access_denials"] == 3
    assert issues["denials_by_stage"] == {"site_rules": 1, "document": 2}
    assert issues["verification_stops"] == 1
    assert issues["responsibility"]["unresolved"] == 1
    assert batch["transient_count"] == 1
    sources = await read_result(batch["run_id"], section="sources", verify_full=True)
    assert sources["total"] == len(results)


@pytest.mark.parametrize("error", ["RulesTcpTimeoutError", "RulesAwaitHeadersTimeoutError"])
def test_rules_timeout_reports_next_step_without_dropping_the_failure(error):
    from magic_scraper.acquisition_diagnosis import diagnose_failure

    failure = dict(
        stage="site_rules", reason="robots_unavailable", rules=dict(state="network_error", error=error)
    )
    diagnosis = diagnose_failure(failure)
    assert diagnosis["responsibility"] == "unresolved"
    assert diagnosis["action"] == (
        "check_rules_tcp_connectivity" if error == "RulesTcpTimeoutError" else "check_rules_response_latency"
    )
