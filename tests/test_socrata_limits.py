"""Offline checks for the actual Socrata offset and limit sent on each request."""

import asyncio

import httpx
import pytest

from abom81.fastapi_harvest import harvest_socrata


def run_harvest(monkeypatch, available, *, count_status=200, **options):
    pages = []

    def respond(request):
        query = request.url.params
        if query.get("$select") == "count(*)":
            # An error body must never be trusted as a successful zero count.
            count = available if count_status == 200 else 0
            return httpx.Response(count_status, json=[{"count": str(count)}])
        offset, limit = int(query["$offset"]), int(query["$limit"])
        pages.append((offset, limit))
        stop = min(available, offset + limit)
        return httpx.Response(200, json=[{"id": i} for i in range(offset, stop)])

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client)
    result = asyncio.run(harvest_socrata("https://example.invalid/resource/data.json", **options))
    return result, sorted(pages)


def test_small_cap_limits_request(monkeypatch):
    result, pages = run_harvest(monkeypatch, 100_000, max_records=2000, page_size=50_000)
    assert pages == [(0, 2000)]
    assert result["page_size"] == 50_000
    assert result["n"] == result["total"] == len(result["records"]) == 2000
    assert result["truncated_in_response"] is False


@pytest.mark.parametrize("available, cap", [(5000, 2003), (2003, 5000), (2003, 0)])
def test_partial_final_page_and_response_sample(monkeypatch, available, cap):
    result, pages = run_harvest(monkeypatch, available, max_records=cap, page_size=1000)
    assert pages == [(0, 1000), (1000, 1000), (2000, 3)]
    assert result["pages"] == 3
    assert result["n"] == result["total"] == 2003
    assert result["records"] == [{"id": i} for i in range(2000)]
    assert result["truncated_in_response"] is True


@pytest.mark.parametrize("cap", [0, 2000])
def test_zero_count_skips_data_requests(monkeypatch, cap):
    result, pages = run_harvest(monkeypatch, 0, max_records=cap)
    assert pages == []
    assert result["ok"] and result["records"] == []
    assert result["n"] == result["total"] == result["pages"] == 0


@pytest.mark.parametrize("available, cap, last_limit", [(100, 5, 2), (5, 0, 3)])
def test_failed_count_still_fetches_pages(monkeypatch, available, cap, last_limit):
    result, pages = run_harvest(monkeypatch, available, count_status=503, max_records=cap, page_size=3)
    assert pages == [(0, 3), (3, last_limit)]
    assert result["ok"] and result["n"] == 5
    assert result["partial_failures"] == [{"stage": "count", "status": 503}]
