import json
from pathlib import Path

from test_event_capture import event_site as fixture, policy
from magic_scraper.acquisition import acquire_site
from magic_scraper.acquisition_spec import AcquisitionRequest
from magic_scraper.frontier_spec import FrontierRequest

event_site = fixture


async def test_large_stream_records_acquire_hidden_file_and_extract_csv(event_site, tmp_path):
    base, _, hits, _ = event_site
    url = base + "/push?mode=sse&count=10003"
    req = AcquisitionRequest(
        discovery=FrontierRequest(
            url=url,
            allow_private=True,
            respect_robots=False,
            delay=0,
            conventional_documents=False,
            recover_links=False,
            max_requests=30,
        ),
        browser_jobs=[policy(url, event_capture={"window_seconds": 5}, max_seconds=60)],
        downloads={"delay": 0},
        delimited={"header": "first_row"},
        max_seconds=120,
        max_requests=100,
        extract_pdf=False,
        extract_parquet=False,
    )
    result = await acquire_site(req, tmp_path)
    jobs = [json.loads(x) for x in (tmp_path / "jobs.jsonl").read_text().splitlines()]
    browser = next(j for j in jobs if j["kind"] == "browser")
    assert browser["result"]["events"]["messages"] == 10004, browser["result"]
    artifact = browser["artifacts"]["event_records"]
    records = [json.loads(x) for x in Path(artifact["path"]).read_text().splitlines()]
    values = [r["record"] for r in records if r.get("event_name") == "record"]
    assert [r["id"] for r in values] == list(range(10003))
    assert values[-1]["name"] == "café 10002"
    files = [j for j in jobs if j["kind"] == "file"]
    parsed = [j for j in jobs if j["kind"] == "delimited"]
    assert len(files) == len(parsed) == 1, jobs
    assert files[0]["status"] == parsed[0]["status"] == "complete"
    csv = [json.loads(x) for x in Path(parsed[0]["artifacts"]["dataset"]["path"]).read_text().splitlines()]
    assert len(csv) == 1 and csv[0]["values"] == ["1", "acquired"]
    assert result["pipeline_exhausted"], result
    before = dict(hits)
    repeated = await acquire_site(req, tmp_path)
    assert repeated["stages_this_run"] == 0 and dict(hits) == before
