"""Failed reads retain failure phase and may be selectively revisited without retrying denials."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from magic_scraper import keychain_results as store, page_batch
from magic_scraper.keychain import scrape_batch
from magic_scraper.models import DiscoveryRequest, Observation
from magic_scraper.page_scrape import scrape_pages
from magic_scraper.pages.fetch import _record
from magic_scraper.pages.results import _acquisition_failure
from magic_scraper.transport import Transport


@pytest.mark.parametrize(
    "status,attempts,state,transient",
    [
        (511, 1, "authentication_required", False),
        (403, 1, "forbidden", False),
        (523, 2, "server_error", True),
    ],
)
async def test_failed_rules_never_retry_authentication(
    tmp_path, monkeypatch, status, attempts, state, transient
):
    monkeypatch.setattr(store, "ROOT", tmp_path / "runs")
    paths = []

    def serve(req):
        paths.append(req.url.path)
        return httpx.Response(status)

    policy = DiscoveryRequest(url="https://shop.test/p", delay=0, allow_private=True, max_pages=1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        result = await scrape_pages(policy, transport=Transport(policy, client=client), use_memory=False)
    assert paths == ["/robots.txt"] * attempts
    trace = result["acquisition_failure"]
    assert trace["rules"]["state"] == state and trace["transient"] is transient


def test_body_read_failure_retains_http_status_separately():
    url = "https://shop.test/p"
    obs = Observation(url=url, requested_url=url, state="network_error", error="DocumentBodyTimeoutError")
    documents = SimpleNamespace(failed_body_response=(200, {"set-cookie": "private"}))
    trace = []
    _record(trace, obs, documents)
    run = SimpleNamespace(
        rendering={"started": True, "document_requests": 1, "documents_rendered": 0},
        stop="network_error",
        observation=obs,
        document_trace=trace,
    )
    result = _acquisition_failure(run, {})
    assert result["stage"] == "response_body" and not result["transient"]
    assert trace[0]["status_code"] == 200 and trace[0]["body_incomplete"]
    assert "private" not in str(result) and obs.status_code is None


async def test_revisit_only_transient_once(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "ROOT", tmp_path / "runs")
    urls = ["https://shop.test/" + k for k in ("blocked", "broken", "gone", "rules")]
    cases = {
        "blocked": ("forbidden", False),
        "broken": ("network_error", True),
        "gone": ("not_found", False),
        "rules": ("robots_unavailable", False),
    }

    async def run(request, **kw):
        reason, transient = cases[request.url.rsplit("/", 1)[-1]]
        return {
            "status": "failed",
            "stop": reason,
            "acquisition_failure": {"reason": reason, "transient": transient},
        }

    mock = AsyncMock(side_effect=run)
    monkeypatch.setattr(page_batch, "scrape_pages", mock)
    first = await scrape_batch(urls=urls)
    assert first["transient_count"] == 1
    second = await scrape_batch(retry_from=first["run_id"], retry_transient_only=True)
    assert second["processed"] == 1 and second["transient_count"] == 0
    assert mock.await_args.args[0].url == urls[1]
    third = await scrape_batch(retry_from=second["run_id"], retry_transient_only=True)
    assert third["status"] == "no_match" and mock.await_count == 5
    with pytest.raises(ValueError, match="retry_from"):
        await scrape_batch(urls=urls, retry_transient_only=True)
