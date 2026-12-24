"""Check HTTP validators and incremental checkpoints without network access."""

import httpx
import pytest

from abom81 import incremental


URL = "https://data.example/items"


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(incremental, "_STATE_DIR", tmp_path)


def replies(monkeypatch, *responses):
    remaining = iter(responses)
    requests = []

    def get(url, *, headers, **kwargs):
        requests.append((url, headers))
        return next(remaining)

    monkeypatch.setattr(httpx, "get", get)
    return requests


@pytest.mark.parametrize("status", [302, 404, 429, 503])
def test_error_response_does_not_advance_cache(monkeypatch, status):
    requests = replies(
        monkeypatch,
        httpx.Response(200, headers={"ETag": '"original"'}, text="ok"),
        httpx.Response(status, headers={"ETag": '"error"'}, text="try later"),
        httpx.Response(304),
    )
    assert incremental.conditional_fetch(URL)["content"] == "ok"
    failure = incremental.conditional_fetch(URL)
    assert failure["changed"] is None and failure["status"] == status
    assert "content" not in failure and failure["error"]
    assert incremental.conditional_fetch(URL)["changed"] is False
    assert requests[-1][1]["If-None-Match"] == '"original"'


def test_304_without_prior_validators_is_not_a_cache_hit(monkeypatch):
    replies(monkeypatch, httpx.Response(304))
    assert incremental.conditional_fetch(URL)["changed"] is None


def test_new_response_can_remove_validators_without_erasing_cursor(monkeypatch):
    requests = replies(
        monkeypatch,
        httpx.Response(200, headers={"ETag": '"abc"', "Last-Modified": "Mon, 10 Nov 2025 13:00:00 GMT"}),
        httpx.Response(200, text="new content"),
        httpx.Response(200, text="again"),
    )
    incremental.set_watermark("daily", "id", [{"id": 18}])
    for _ in range(3):
        assert incremental.conditional_fetch(URL, "daily")["changed"] is True
    assert "If-None-Match" in requests[1][1] and "If-Modified-Since" in requests[1][1]
    assert "If-None-Match" not in requests[2][1] and "If-Modified-Since" not in requests[2][1]
    assert incremental.get_watermark("daily") == 18


def test_reused_name_never_sends_another_urls_validators(monkeypatch):
    requests = replies(
        monkeypatch,
        httpx.Response(200, headers={"ETag": '"abc"'}),
        httpx.Response(200, text="other"),
    )
    incremental.conditional_fetch(URL, "daily")
    incremental.conditional_fetch("https://other.example/items", "daily")
    assert "If-None-Match" not in requests[1][1]


def test_numeric_checkpoint_sorts_numerically_and_keeps_highest_seen():
    incremental.set_watermark("daily", "id", [{"id": 99}, {"id": 100}, {"id": 9}])
    assert incremental.get_watermark("daily") == 100
    incremental.set_watermark("daily", "id", [{"id": 10}])
    assert incremental.get_watermark("daily") == 100
    incremental.set_watermark("zero", "id", [{"id": 0}])
    assert incremental.socrata_incremental_where("zero", "id") == "id > '0'"
