# ruff: noqa: F401, F811
"""Ordinary response evidence never re-fetches a POST or invents a unique join."""

import copy
import asyncio
import hashlib
import json
import sqlite3
from email.utils import formatdate

import pytest

from normal_response_fixture import ordinary_site, FORM
from test_browser_files import request, manifest
from test_native_downloads import rows
from magic_scraper.explore import explore
from magic_scraper.native_download_spec import NativeDownloadOptions
from magic_scraper.normal_responses import ordinary_headers
from magic_scraper.browser_inspection import inspect_file, response_summary, validate_shape


def options(base, **native):
    return request(
        base + "/root",
        native_downloads=NativeDownloadOptions(**native),
        max_action_depth=3,
        allowed_read_posts=[base + FORM],
    )


@pytest.mark.parametrize(
    "mode,attachment", [("post", True), ("get", True), ("frame", True), ("popup", True), ("post", False)]
)
async def test_actual_form_exports_and_handoff_have_no_extra_request(
    ordinary_site, tmp_path, mode, attachment
):
    base, state = ordinary_site
    state.update(mode=mode, attachment=attachment)
    req = options(base)
    result, report = await explore(req, tmp_path)
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    assert result["metrics"]["requests"] == sum(state["hits"].values())
    assert len(state["bodies"]) == (0 if mode == "get" else 1)
    captures = manifest(tmp_path)["records"]
    assert len(captures) == 1 and captures[0]["inspection"]["eligible"]
    assert captures[0]["schema_version"] == 3
    assert captures[0]["sha256"] == hashlib.sha256(state["payload"]).hexdigest()
    responses = rows(tmp_path, "native-responses")
    assert len(responses) == 1 and responses[0]["source"] == "playwright_response"
    assert responses[0]["frame_token"] and responses[0]["transport_error"] == ""
    assert not rows(tmp_path, "native-retries")
    assert state["hits"]["/unrelated"] > 0  # Does not become a failed download.
    before = dict(state["hits"])
    reuse, _ = await explore(req, tmp_path)
    assert reuse["metrics"]["requests"] == 0 and before == dict(state["hits"])
    for p in tmp_path.rglob("*"):
        if p.is_file():
            assert b"DO_NOT_SAVE_ORDINARY_SECRET" not in p.read_bytes()
            assert b"ORDINARY_PRIVATE" not in p.read_bytes()


@pytest.mark.parametrize(
    "status,classification", [(401, "authentication_required"), (403, "forbidden"), (404, "not_found")]
)
async def test_ordinary_failed_attachment_has_actual_status(ordinary_site, tmp_path, status, classification):
    base, state = ordinary_site
    state.update(status=status, failures=10)
    req = options(base)
    result, _ = await explore(req, tmp_path)
    assert result["ui_frontier_status"] == "partial"
    responses = rows(tmp_path, "native-responses")
    assert len(responses) == 1 and responses[0]["classification"] == classification
    assert len(state["bodies"]) == 1
    assert not any(c["inspection"]["eligible"] for c in manifest(tmp_path)["records"])
    before = dict(state["hits"])
    reuse, _ = await explore(req, tmp_path)
    assert reuse["metrics"]["requests"] == 0 and before == dict(state["hits"])


@pytest.mark.parametrize("status", [429, 503])
async def test_ordinary_retry_after_and_verified_replay(ordinary_site, tmp_path, status):
    base, state = ordinary_site
    state.update(status=status, failures=1, headers=[("Retry-After", "0")])
    req = options(base, max_wait_seconds=10)
    result, report = await explore(req, tmp_path)
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    assert state["bodies"] == ["where=kind%3D1"] * 2
    assert result["metrics"]["requests"] == sum(state["hits"].values())
    assert rows(tmp_path, "native-retries")[0]["status"] == "succeeded"
    assert sum(c["inspection"]["eligible"] for c in manifest(tmp_path)["records"]) == 1


async def test_two_frames_different_post_selections_stay_ambiguous(ordinary_site, tmp_path):
    base, state = ordinary_site
    state["mode"] = "ambiguous"
    req = options(base)
    result, report = await explore(req, tmp_path)
    assert result["ui_frontier_status"] == "partial", report["ui"]
    assert set(state["bodies"]) == {"where=kind%3D1", "where=kind%3D2"}
    responses = rows(tmp_path, "native-responses")
    assert len(responses) == 2 and len({r["post_data_sha256"] for r in responses}) == 2
    assert len({r["frame_token"] for r in responses}) == 2
    assert all(d["correlation"] == "ambiguous" for d in rows(tmp_path, "native-downloads"))
    assert all(
        c["inspection"]["classification"] == "response_uncertain" for c in manifest(tmp_path)["records"]
    )


@pytest.mark.parametrize(
    "headers", [[("Retry-After", "2"), ("Retry-After", "600")], [("Retry-After", "2, 600")]]
)
async def test_repeated_or_combined_cooldown_holds_without_replay(ordinary_site, tmp_path, headers):
    base, state = ordinary_site
    state.update(status=429, failures=10, headers=headers)
    req = options(base, max_wait_seconds=10)
    result, _ = await explore(req, tmp_path)
    assert result["ui_frontier_status"] == "partial" and len(state["bodies"]) == 1
    assert rows(tmp_path, "native-responses")[0]["metadata_incomplete"]
    assert not rows(tmp_path, "native-retries")[0]["history"][0]["retryable"]
    reuse, _ = await explore(req, tmp_path)
    assert reuse["metrics"]["requests"] == 0


def test_header_dates_and_quoted_commas_are_not_combined_values():
    headers = [
        {"name": "Retry-After", "value": formatdate(1900000000, usegmt=True)},
        {"name": "Content-Disposition", "value": 'attachment; filename="a,b.csv"'},
    ]
    assert ordinary_headers(headers, NativeDownloadOptions())[1] == ""
    headers[0]["value"] += ", " + formatdate(2000000000, usegmt=True)
    assert ordinary_headers(headers, NativeDownloadOptions())[1] == "ordinary_ambiguous_response_header"


@pytest.mark.parametrize("layout", ["post", "frame", "popup"])
async def test_redirect_hop_is_admitted_once_and_unrelated_redirect_ignored(ordinary_site, tmp_path, layout):
    base, state = ordinary_site
    state.update(mode="redirect", layout=layout, unrelated_redirect=True)
    req = options(base)
    result, report = await explore(req, tmp_path)
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    assert result["metrics"]["requests"] == sum(state["hits"].values())
    assert state["bodies"] == ["where=kind%3D1"] and state["hits"]["/final.csv"] == 1
    response = next(r for r in rows(tmp_path, "native-responses") if r["url"].endswith("/final.csv"))
    assert response["network_id"] and response["redirected_from_fetch_id"]
    assert response["fetch_id"] != response["redirected_from_fetch_id"]
    assert not rows(tmp_path, "native-retries")
    assert manifest(tmp_path)["records"][0]["inspection"]["eligible"]
    before = dict(state["hits"])
    reuse, _ = await explore(req, tmp_path)
    assert reuse["metrics"]["requests"] == 0 and before == dict(state["hits"])


@pytest.mark.parametrize("case", ["scope", "write", "post", "budget", "body_only"])
async def test_ordinary_redirect_policy_prevents_unadmitted_hop(ordinary_site, tmp_path, case):
    base, state = ordinary_site
    state["mode"] = "redirect"
    req = options(base)
    if case in {"scope", "body_only"}:
        state["redirect_location"] = base.replace("127.0.0.1", "localhost") + "/final.csv"
    elif case == "write":
        state["redirect_location"] = "/delete"
    elif case == "post":
        state["redirect_status"] = 307
    else:
        req.max_requests = 5
    if case == "body_only":
        req.native_downloads = None
    result, report = await explore(req, tmp_path)
    assert any(n.get("blocked") for n in report["ui"]["network"])
    assert not manifest(tmp_path)["records"]
    assert state["hits"]["/final.csv"] == state["hits"]["/delete"] == 0
    assert state["bodies"] == ["where=kind%3D1"]
    assert result["metrics"]["requests"] == sum(state["hits"].values())


@pytest.mark.parametrize("damage", ["source", "body", "frame", "token", "admission"])
async def test_ordinary_provenance_corruption_rejected_before_network(ordinary_site, tmp_path, damage):
    from magic_scraper.batch_spec import digest
    from magic_scraper.recipes import canonical
    from magic_scraper.ui_checkpoint import manifest as seal

    base, state = ordinary_site
    req = options(base)
    await explore(req, tmp_path)
    with sqlite3.connect(tmp_path / "ui.sqlite3") as db:
        key, body = db.execute("SELECT key,body FROM entries WHERE kind='native_response' LIMIT 1").fetchone()
        value = json.loads(body)
        field, replacement = {
            "source": ("source", "browser_fetch"),
            "body": ("post_data_sha256", "0" * 64),
            "frame": ("frame_token", "0" * 32),
            "token": ("request_token", "0" * 32),
            "admission": ("admitted", False),
        }[damage]
        value[field] = replacement
        raw = canonical(value)
        db.execute(
            "UPDATE entries SET body=?,hash=?,bytes=? WHERE kind='native_response' AND key=?",
            (raw, digest(raw), len(raw.encode()), key),
        )
        marks = {(k, v): (h, n) for k, v, h, n in db.execute("SELECT kind,key,hash,bytes FROM entries")}
        db.execute("UPDATE meta SET value=? WHERE key='manifest'", (canonical(seal(marks)),))
        db.execute(
            "UPDATE meta SET value=? WHERE key='bytes'", (canonical(sum(v[1] for v in marks.values())),)
        )
    before = dict(state["hits"])
    with pytest.raises(ValueError, match="provenance"):
        await explore(req, tmp_path)
    assert before == dict(state["hits"])


def test_new_summary_versions_and_mixed_evidence_are_conservative(tmp_path):
    path = tmp_path / "data.csv"
    path.write_bytes(b"id,value\n1,example\n")
    raw = dict(
        scheme="http",
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        bytes=path.stat().st_size,
        name="data.csv",
    )
    responses = {
        "a": dict(source="playwright_response", response_state="observed", classification="accessible"),
        "b": dict(response_state="observed", classification="accessible"),
    }
    event = dict(response_candidates=["a", "b"])
    summary = response_summary(event, responses)
    assert summary["mode"] == "mixed"
    inspected = inspect_file(path, raw, summary)
    assert inspected["version"] == 2 and not inspected["eligible"]
    validate_shape(inspected)
    corrupt = copy.deepcopy(inspected)
    corrupt["version"] = 1
    with pytest.raises(ValueError, match="source version"):
        validate_shape(corrupt)


@pytest.mark.parametrize("case", ["timeout", "headers", "pending", "count"])
async def test_missing_or_bounded_metadata_never_releases_ambiguous_payloads(
    ordinary_site, tmp_path, monkeypatch, case
):
    from playwright.async_api import Response

    base, state = ordinary_site
    req = options(base)
    original = Response.headers_array

    async def delayed(response):
        if response.request.method == "POST":
            if case == "timeout":
                raise TimeoutError("fixture metadata unavailable")
            if case == "pending":
                await asyncio.sleep(0.3)
        return await original(response)

    monkeypatch.setattr(Response, "headers_array", delayed)
    if case == "headers":
        req.native_downloads.max_header_count = 2
    if case in {"pending", "count"}:
        state["mode"] = "ambiguous"
        if case == "pending":
            req.native_downloads.max_pending_events = 1
        else:
            req.native_downloads.max_responses = 1
    result, _ = await explore(req, tmp_path)
    assert result["ui_frontier_status"] == "partial"
    assert not any(c["inspection"]["eligible"] for c in manifest(tmp_path)["records"])


@pytest.mark.parametrize(
    "mime",
    ["application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "application/x-example-export"],
)
async def test_download_event_finds_metadata_without_known_mime_or_attachment(
    ordinary_site, tmp_path, mime, monkeypatch
):
    from playwright.async_api import Response

    original = Response.headers_array

    async def delayed(response):
        await asyncio.sleep(0.25)
        return await original(response)

    monkeypatch.setattr(Response, "headers_array", delayed)
    base, state = ordinary_site
    state.update(content_type=mime, attachment=False)
    req = options(base)
    result, report = await explore(req, tmp_path)
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    assert len(state["bodies"]) == 1
    capture = manifest(tmp_path)["records"][0]
    assert capture["schema_version"] == 3 and capture["inspection"]["eligible"]
    assert rows(tmp_path, "native-responses")[0]["headers"]["content-type"] == mime
    before = dict(state["hits"])
    reuse, _ = await explore(req, tmp_path)
    assert reuse["metrics"]["requests"] == 0 and before == dict(state["hits"])
