"""Offline, inert fixtures for the two-script access interstitial."""

import json

import httpx
import pytest

from magic_scraper import keychain_results
from magic_scraper.acquisition_diagnosis import diagnose_failure
from magic_scraper.models import Observation
from magic_scraper.page_batch import merge
from magic_scraper.pages.results import _kpsdk_interstitial
from test_acquisition_failure import read

MARKUP = (
    "<html><head></head><body><script>window.KPSDK={};</script>"
    '<script src="?x-kpsdk-im=private-script"></script></body></html>'
)
HEADERS = {"X-KPSDK-CT": "private-ct", "X-KPSDK-R": "private-r", "Set-Cookie": "id=private-cookie"}


async def test_access_stop_round_trip_and_batch_count(tmp_path, monkeypatch):
    def serve(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(400, html=MARKUP, headers=HEADERS)

    result = await read(serve)
    assert result["stop"] == "http_error" and result["requests"] == 2 and result["pages"] == 0
    assert "recovery" not in result and "suggested_tool" not in result
    failure = result["acquisition_failure"]
    assert failure["stage"] == "document" and failure["reason"] == "http_error"
    assert failure["document_trace"][-1]["status_code"] == 400
    assert failure["kpsdk_interstitial"] is True and failure["transient"] is False
    assert failure["diagnosis"] == {
        "problem": "access_interstitial",
        "responsibility": "external",
        "action": "ask_publisher_about_access",
        "verification": True,
        "transient": False,
    }

    monkeypatch.setattr(keychain_results, "ROOT", tmp_path)
    path = keychain_results.run_path(keychain_results.save_failure_trace(failure))
    raw = (path / "acquisition_failure.jsonl").read_text()
    assert "private" not in raw and "window.KPSDK" not in raw and "x-kpsdk" not in raw.lower()
    saved = json.loads(raw)
    assert saved.pop("diagnosis") == diagnose_failure(saved) == failure["diagnosis"]
    batch = merge([dict(result, url="http://127.0.0.1/first")], {}, None)
    assert batch["acquisition_issues"]["verification_stops"] == 1
    assert "pending_count" not in batch


@pytest.mark.parametrize(
    "changes",
    [
        {"status_code": 200},
        {"state": "challenge"},
        {"truncated": True},
        {"incomplete_status_code": 400},
        {"headers": {"content-type": "text/plain"}},
        {"response_header_pairs": [("x-kpsdk-ct", "")]},
        {"response_header_pairs": [("x-kpsdk-r", "")]},
        {"body": "<html>Invalid parameter</html>"},
        {"body": MARKUP.replace("<body>", "<body>Product")},
        {"body": MARKUP.replace("<body>", "<body><img src='item'>")},
        {"body": MARKUP.replace("<head>", "<head><script></script>")},
        {"body": MARKUP.replace("<script>", '<script type="application/json">')},
        {"body": MARKUP.replace("window.KPSDK", "// window.KPSDK")},
        {"body": MARKUP.replace("={}", "=={}")},
        {"body": MARKUP.replace("={}", "=")},
        {"body": MARKUP.replace('"></script>', '">example()</script>')},
        {"body": MARKUP.replace("window.KPSDK", "window.example")},
        {"body": MARKUP.replace("?x-kpsdk-im", "?other=x-kpsdk-im")},
        {"body": MARKUP.replace("?x-kpsdk-im", "#x-kpsdk-im")},
        {"body": MARKUP.replace("?x-kpsdk-im", "https://[invalid/?x-kpsdk-im")},
        *[{"body": f"<{tag}>{MARKUP}</{tag}>"} for tag in ("pre", "code", "template")],
    ],
)
def test_partial_or_ambiguous_evidence_is_insufficient(changes):
    obs = Observation(
        url="https://example.test/",
        requested_url="https://example.test/",
        state="http_error",
        status_code=400,
        headers={"content-type": "Text/HTML; charset=utf-8"},
        response_header_pairs=list(HEADERS.items()),
        body=MARKUP,
    )
    assert _kpsdk_interstitial(obs)
    assert not _kpsdk_interstitial(obs.model_copy(update=changes))


def test_receipt_requires_literal_evidence_and_complete_final_document():
    hop = {"state": "http_error", "status_code": 400}
    failure = {"stage": "document", "reason": "http_error", "document_trace": [hop]}
    for evidence in ({}, {"kpsdk_interstitial": "true"}, {"kpsdk_interstitial": 1}):
        diagnosis = diagnose_failure(failure | evidence)
        assert diagnosis["problem"] == "bad_request" and not diagnosis["verification"]
    failure["kpsdk_interstitial"] = True
    for changed in (
        {"stage": "site_rules", "reason": "robots_disallow"},
        {"stage": "address_policy", "reason": "address_rejected"},
        {"document_trace": [dict(hop, body_incomplete=True)]},
        {"document_trace": [hop, dict(hop, status_code=402)]},
    ):
        assert not diagnose_failure(failure | changed)["verification"]
