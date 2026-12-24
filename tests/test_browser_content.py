# ruff: noqa: F401, F811
# Imported pytest fixtures are injected into test function parameters.

"""Downloaded access pages must never become dataset rows, including after retry."""

import hashlib
import json
import tracemalloc

import pytest

from magic_scraper.browser_content import inspect_body
from magic_scraper.browser_inspection import inspect_file, response_summary, verify_inspection
from magic_scraper.acquisition import acquire_site
from magic_scraper.acquisition_spec import AcquisitionRequest
from magic_scraper.delimited import extract_delimited
from magic_scraper.delimited_spec import DelimitedRequest
from magic_scraper.explore import explore
from test_native_downloads import native_site, options
from test_browser_files import manifest, request

CHALLENGE = b'<!doctype html><html><head><title>Just a moment</title></head><body><script src="/cdn-cgi/challenge-platform/h/g/orchestrate/chl_page/v1"></script><h1>Verify you are human</h1></body></html>'
LOGIN = b'<!doctype html><html><title>Sign in</title><form><input name="user"><input type="password"><button>Sign in</button></form></html>'
GOOD = b"id,value\n1,real export\n"


def captured(tmp_path, body, name="export.bin", scheme="http"):
    path = tmp_path / "body"
    path.write_bytes(body)
    raw = dict(name=name, scheme=scheme, sha256=hashlib.sha256(body).hexdigest(), bytes=len(body))
    return path, raw


@pytest.mark.parametrize(
    "body,name,expected",
    [
        (CHALLENGE, "x.bin", "challenge"),
        (LOGIN, "x.bin", "authentication_required"),
        (CHALLENGE, "x.csv", "challenge"),
        (
            b"<!doctype html><html><title>Manual</title><p>verify you are human</p></html>",
            "manual.html",
            "no_access_signal",
        ),
        (
            b"<!doctype html><html><title>Manual</title><p>verify you are human</p></html>",
            "export.csv",
            "content_mismatch",
        ),
        (b'{"example":"verify you are human <html>"}', "data.json", "no_access_signal"),
        (b"example,value\n1,verify you are human <html>\n", "data.csv", "no_access_signal"),
        (
            b"<html><title>Sign in tutorial</title><pre><form><input type=password></form></pre></html>",
            "manual.html",
            "no_access_signal",
        ),
        (
            b"<html><title>Sign in tutorial</title><template><form><input type=password></form></template></html>",
            "manual.html",
            "no_access_signal",
        ),
        (
            b"<html><title>Sign in</title><form hidden><input type=password></form></html>",
            "manual.html",
            "no_access_signal",
        ),
        (
            b'<html><title>Sign in</title><form style="display:none"><input type=password></form></html>',
            "manual.html",
            "no_access_signal",
        ),
        (
            b'<html><title>Just a moment</title><!-- <script src="/cdn-cgi/challenge-platform/foo"></script> --></html>',
            "manual.html",
            "no_access_signal",
        ),
        (
            b'<html><title>Just a moment</title><script>const sample="<form id=challenge-form>";</script></html>',
            "manual.html",
            "no_access_signal",
        ),
        (
            b'<html><title>Contact</title><iframe src="https://challenges.cloudflare.com/widget"></iframe></html>',
            "form.html",
            "no_access_signal",
        ),
        (b"%PDF-1.7\x00\xff<html>verify you are human", "document.pdf", "no_access_signal"),
        (
            "\ufeff<html><title>Sign in</title><form><input type=password></form></html>".encode("utf-16"),
            "x.bin",
            "authentication_required",
        ),
        (b"<!-- prefix -->\n" + CHALLENGE, "x.bin", "challenge"),
    ],
)
def test_content_signals_are_structural(tmp_path, body, name, expected):
    path, raw = captured(tmp_path, body, name)
    result = inspect_file(path, raw)
    assert result["classification"] == expected
    assert result["eligible"] == (expected == "no_access_signal")
    raw["inspection"] = result
    assert verify_inspection(path, raw) == result


def test_large_html_streams_and_late_access_signal_is_seen(tmp_path):
    path = tmp_path / "large.html"
    with path.open("wb") as stream:
        stream.write(b"<html><title>Sign in</title>")
        for _ in range(100000):
            stream.write(b"<div>ordinary text, no access signal</div>")
        stream.write(b"<form><input type=password></form></html>")
    tracemalloc.start()
    result = inspect_body(path)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert result["classification"] == "authentication_required"
    assert result["complete"] and result["scanned_bytes"] == path.stat().st_size
    assert peak < 2 * 1024**2


@pytest.mark.parametrize(
    "body", [b'<html><a data-long="' + b"x" * 200000, b"<html>" + b"<div>" * 300, b"<html>\xff"]
)
def test_parser_limits_are_explicit(tmp_path, body):
    path, raw = captured(tmp_path, body)
    value = inspect_file(path, raw)
    assert value["classification"] == "inspection_limit" and not value["eligible"]
    assert value["body"]["scanned_bytes"] <= 131072


def test_resealed_clean_claim_does_not_override_original_body(tmp_path):
    path, raw = captured(tmp_path, LOGIN)
    raw["inspection"] = inspect_file(path, raw)
    raw["inspection"].update(classification="no_access_signal", eligible=True)
    with pytest.raises(ValueError, match="original payload"):
        verify_inspection(path, raw)


def test_ambiguous_native_candidates_cannot_admit_failed_response(tmp_path):
    path, raw = captured(tmp_path, GOOD, "export.csv")
    responses = {
        "a": dict(response_state="observed", classification="accessible"),
        "b": dict(response_state="observed", classification="challenge"),
    }
    summary = response_summary(dict(response_candidates=["a", "b"]), responses)
    value = inspect_file(path, raw, summary)
    assert summary["candidates"] == 2 and value["classification"] == "challenge"
    assert not value["eligible"]


def read_jobs(out):
    return [json.loads(x) for x in (out / "jobs.jsonl").read_text().splitlines()]


def acquisition(base):
    return AcquisitionRequest.model_validate(
        dict(
            discovery=dict(
                url=base + "/page",
                allow_private=True,
                respect_robots=False,
                delay=0,
                max_depth=0,
                conventional_documents=False,
                recover_links=False,
            ),
            browser_jobs=[options(base).model_dump(exclude_unset=True)],
            delimited=dict(delimiter=","),
            follow_record_links=False,
            max_requests=100,
            max_seconds=120,
        )
    )


@pytest.mark.parametrize(
    "payload,headers,classification",
    [
        (CHALLENGE, [], "challenge"),
        (LOGIN, [], "authentication_required"),
        (b"<html><title>Please wait</title></html>", [("cf-mitigated", "challenge")], "challenge"),
    ],
)
async def test_actual_acquisition_quarantines_then_recovers(
    native_site, tmp_path, payload, headers, classification
):
    base, state = native_site
    state.update(failures=0, payload=payload, extra=headers, filename="export.csv", content_type="text/html")
    req = acquisition(base)
    first = await acquire_site(req, tmp_path)
    assert not first["pipeline_exhausted"]
    jobs = read_jobs(tmp_path)
    assert not [j for j in jobs if j["kind"] == "delimited"]
    browser = next(j for j in jobs if j["kind"] == "browser")
    source = tmp_path / "jobs" / browser["id"]
    bad = manifest(source)["records"][0]
    assert bad["schema_version"] == 2 and bad["inspection"]["classification"] == classification
    assert (source / "browser-blobs" / bad["sha256"]).read_bytes() == payload
    with pytest.raises(ValueError, match="quarantined capture"):
        extract_delimited(
            DelimitedRequest(source_dir=str(source), delimiter=","), tmp_path / "blocked-reader"
        )
    before = sum(state["hits"].values())
    again = await acquire_site(req, tmp_path)
    assert again["requests_this_run"] == 0 and sum(state["hits"].values()) == before
    state.update(payload=GOOD, extra=[], content_type="text/csv")
    req.retry_failed = True
    req.browser_jobs[0].retry_failed = True
    final = await acquire_site(req, tmp_path)
    assert final["pipeline_exhausted"], final
    readers = [j for j in read_jobs(tmp_path) if j["kind"] == "delimited"]
    assert len(readers) == 1 and readers[0]["result"]["accepted"] and readers[0]["result"]["rows"] == 2
    assert len(manifest(source)["records"]) == 2
    assert next(r for r in manifest(source)["records"] if r["id"] == bad["id"]) == bad
    before = sum(state["hits"].values())
    final = await acquire_site(req, tmp_path)
    assert (
        final["requests_this_run"] == final["stages_this_run"] == 0 and sum(state["hits"].values()) == before
    )


async def test_body_validation_without_native_headers_and_good_sibling(native_site, tmp_path):
    base, state = native_site
    state.update(failures=0, payload=CHALLENGE, content_type="text/html", mode="sibling")
    result, report = await explore(request(base + "/page", max_action_depth=1), tmp_path)
    assert result["ui_failed_branches"] == 1 and result["ui_frontier_status"] == "partial"
    items = manifest(tmp_path)["records"]
    assert len(items) == 2 and sum(r["inspection"]["eligible"] for r in items) == 1
    assert all((tmp_path / "browser-blobs" / r["sha256"]).is_file() for r in items)
    assert report["ui"]["transitions"][-1]["browser_file_ids"]


async def test_automatic_root_challenge_is_durable(native_site, tmp_path):
    base, state = native_site
    state.update(failures=0, payload=CHALLENGE, content_type="text/html")
    req = request(base + "/auto")
    result, report = await explore(req, tmp_path)
    assert (
        result["ui_frontier_status"] == "partial"
        and report["ui"]["stop_reason"] == "browser_content_requires_repair"
    )
    before = sum(state["hits"].values())
    again, _ = await explore(req, tmp_path)
    assert again["metrics"]["requests"] == 0 and sum(state["hits"].values()) == before
    state.update(payload=GOOD, content_type="text/csv")
    req.retry_failed = True
    final, _ = await explore(req, tmp_path)
    assert final["ui_frontier_status"] == "exhausted"
