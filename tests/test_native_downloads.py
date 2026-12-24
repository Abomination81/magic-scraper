"""Native HTTP status evidence, actual browser recovery and durable deadlines."""

import json
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from email.utils import formatdate

import pytest

from magic_scraper.explore import explore
from magic_scraper.explore_durable import stable_request
from magic_scraper.native_download_spec import NativeDownloadOptions, response_headers, retry_deadline
from test_browser_files import request, manifest


@pytest.fixture
def native_site():
    state = dict(
        hits=Counter(),
        times=[],
        failures=1,
        status=429,
        retry_after="4",
        extra=[],
        mode="single",
        payload=b"id,value\n1,actual file\n",
        require_cookie=False,
        denied=0,
        filename="export.csv",
        content_type="text/csv",
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            state["hits"][self.path] += 1
            if state[
                "require_cookie"
            ] and "magicfiles=FIXTURE_BROWSER_FILE_COOKIE_35" not in self.headers.get("Cookie", ""):
                state["denied"] += 1
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path == "/" + state["filename"]:
                state["times"].append(time.time())
                failed = state["hits"][self.path] <= state["failures"]
                self.send_response(state["status"] if failed else 200)
                self.send_header("Content-Type", state["content_type"])
                self.send_header("Content-Disposition", 'attachment; filename="' + state["filename"] + '"')
                raw = b"temporarily unavailable" if failed else state["payload"]
                if failed:
                    self.send_header("Retry-After", state["retry_after"])
                self.send_header("Set-Cookie", "FIXTURE_NATIVE_COOKIE=secret")
                self.send_header("X-Secret-Token", "FIXTURE_NATIVE_TOKEN")
                for k, v in state["extra"]:
                    self.send_header(k, v)
            else:
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                code = (
                    "const a=document.createElement('a');a.href='/"
                    + state["filename"]
                    + "';a.download='"
                    + state["filename"]
                    + "';a.click();"
                )
                if state["mode"] == "double":
                    code += "a.click();"
                if state["mode"] == "sibling":
                    code = (
                        "const b=document.createElement('a');b.href=window.URL.createObjectURL(new Blob(['saved sibling']));b.download='sibling.txt';b.click();"
                        + code
                    )
                raw = f'<button id="export" onclick="{code}this.disabled=true">Download export</button>'.encode()
                if self.path == "/popup-root":
                    raw = b"<button id=\"open\" onclick=\"window.open('/popup-child','records');this.disabled=true\">Open records</button>"
                elif self.path == "/popup-child":
                    raw = (
                        b'<button id="menu" aria-expanded="false" onclick="this.setAttribute(\'aria-expanded\',\'true\');document.querySelector(\'#choices\').hidden=false">More resources</button><div id="choices" hidden>'
                        + raw
                        + b"</div>"
                    )
                elif self.path == "/auto":
                    raw = (
                        "<script>window.addEventListener('load',()=>{"
                        + code
                        + "})</script><h1>Automatic export</h1>"
                    ).encode()
                if self.path == "/popup-child" and state["mode"] == "auto_popup":
                    raw = (
                        "<script>window.addEventListener('load',()=>{"
                        + code
                        + "})</script><h1>Early popup export</h1>"
                    ).encode()
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", state
    server.shutdown()
    server.server_close()
    thread.join()


def options(base, **native):
    return request(base + "/page", native_downloads=NativeDownloadOptions(**native), max_action_depth=1)


def rows(out, name):
    return [json.loads(line) for line in (out / (name + ".jsonl")).read_text().splitlines()]


@pytest.mark.parametrize("status", [429, 503])
async def test_native_deadline_resume_and_zero_network_reuse(native_site, tmp_path, status):
    base, state = native_site
    state["status"] = status
    req = options(base)
    first, report = await explore(req, tmp_path)
    assert first["ui_pending_branches"] == 1 and report["ui"]["stop_reason"] == "native_retry_wait", report[
        "ui"
    ]
    assert first["ui_failed_branches"] == 0
    responses = rows(tmp_path, "native-responses")
    assert len(responses) == 1 and responses[0]["status"] == status
    assert rows(tmp_path, "native-downloads")[0]["failure"] == "canceled"
    assert first["metrics"]["requests"] == sum(state["hits"].values()) == 3
    before = dict(state["hits"])
    again, _ = await explore(req, tmp_path)
    assert again["metrics"]["requests"] == 0 and before == dict(state["hits"])
    req.native_downloads.max_wait_seconds = 10
    final, report = await explore(req, tmp_path)
    assert final["ui_frontier_status"] == "exhausted", report["ui"]
    assert state["times"][1] - state["times"][0] >= 4
    assert len(manifest(tmp_path)["records"]) == 1
    record = manifest(tmp_path)["records"][0]
    assert (tmp_path / "browser-blobs" / record["sha256"]).read_bytes() == state["payload"]
    retry = rows(tmp_path, "native-retries")[0]
    assert retry["status"] == "succeeded" and retry["attempts"] == 1
    before = dict(state["hits"])
    final, _ = await explore(req, tmp_path)
    assert final["metrics"]["requests"] == final["ui_branches_this_run"] == 0
    assert before == dict(state["hits"])
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert b"FIXTURE_NATIVE_COOKIE" not in path.read_bytes()
            assert b"FIXTURE_NATIVE_TOKEN" not in path.read_bytes()


async def test_native_retry_within_run_and_successful_sibling_preserved(native_site, tmp_path):
    base, state = native_site
    state.update(retry_after="0", mode="sibling")
    result, report = await explore(options(base, max_wait_seconds=10), tmp_path)
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    records = manifest(tmp_path)["records"]
    assert len(records) == 2
    assert {r["scheme"] for r in records} == {"blob", "http"}
    assert state["hits"]["/export.csv"] == 2
    downloads = rows(tmp_path, "native-downloads")
    blobs = [r for r in downloads if r["url"] == "blob:"]
    assert len(blobs) == 2 and all(r["correlation"] == "not_applicable" for r in blobs)
    assert len({r["capture_id"] for r in blobs}) == 1


@pytest.mark.parametrize(
    "status,kind", [(403, "forbidden"), (401, "authentication_required"), (404, "not_found")]
)
async def test_nontransient_native_failure_is_explicit(native_site, tmp_path, status, kind):
    base, state = native_site
    state.update(status=status, failures=10)
    req = options(base, max_wait_seconds=10)
    result, report = await explore(req, tmp_path)
    assert result["ui_failed_branches"] == 1 and not result["ui_pending_branches"]
    assert report["ui"]["transitions"][-1]["reason"] == "native_download:" + kind
    assert state["hits"]["/export.csv"] == 1
    before = dict(state["hits"])
    await explore(req, tmp_path)
    assert before == dict(state["hits"])
    state["failures"] = 0
    req.retry_failed = True
    result, report = await explore(req, tmp_path)
    assert result["ui_frontier_status"] == "exhausted", report["ui"]


async def test_native_attempt_ceiling_can_increase_without_identity_change(native_site, tmp_path):
    base, state = native_site
    state.update(retry_after="0", failures=2)
    req = options(base, max_attempts=1, max_wait_seconds=10)
    result, report = await explore(req, tmp_path)
    assert result["ui_pending_branches"] and report["ui"]["stop_reason"] == "native_retry_attempt_budget"
    req.native_downloads.max_attempts = 3
    result, report = await explore(req, tmp_path)
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    assert state["hits"]["/export.csv"] == 3


async def test_unrepresentable_retry_after_requires_explicit_retry(native_site, tmp_path):
    base, state = native_site
    state["retry_after"] = "9" * 100
    req = options(base, max_wait_seconds=10)
    first, report = await explore(req, tmp_path)
    assert first["ui_failed_branches"] == 1
    assert rows(tmp_path, "native-responses")[0]["retry_at"] is None
    before = dict(state["hits"])
    await explore(req, tmp_path)
    assert before == dict(state["hits"])
    req.retry_failed = True
    result, report = await explore(req, tmp_path)
    assert result["ui_frontier_status"] == "exhausted", report["ui"]


async def test_simultaneous_same_url_downloads_remain_ambiguous(native_site, tmp_path):
    base, state = native_site
    state.update(mode="double", failures=0)
    result, report = await explore(options(base), tmp_path)
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    downloads, responses = rows(tmp_path, "native-downloads"), rows(tmp_path, "native-responses")
    assert len(downloads) == len(responses) == 2
    assert len({r["fetch_id"] for r in responses}) == 2
    assert all(r["correlation"] == "ambiguous" and len(r["response_candidates"]) == 2 for r in downloads)
    assert result["metrics"]["requests"] == sum(state["hits"].values()) == 4


def test_native_policy_is_optional_and_ceilings_do_not_change_identity():
    old = request("https://fixture.test").model_dump()
    assert "native_downloads" not in old
    req = options("https://fixture.test")
    before = stable_request(req.model_dump())
    req.native_downloads.max_attempts = 20
    req.native_downloads.max_wait_seconds = 30
    assert stable_request(req.model_dump()) == before
    req.native_downloads.retry_statuses = [429]
    assert stable_request(req.model_dump()) != before


@pytest.mark.parametrize(
    "raw,minimum,reason",
    [
        ("", 102, "bounded_backoff"),
        ("0", 102, "retry_after"),
        ("8", 108, "retry_after"),
        (formatdate(120, usegmt=True), 120, "retry_after"),
        ("not a date", 102, "invalid_retry_after_backoff"),
        ("9" * 100, None, "retry_after_unrepresentable"),
    ],
)
def test_bounded_retry_after_parser(raw, minimum, reason):
    assert retry_deadline({"retry-after": raw}, 2, now=100, jitter=0) == (minimum, reason)


def test_response_metadata_allowlist_and_bounds():
    opts = NativeDownloadOptions(max_header_count=2)
    assert response_headers(
        [dict(name="Set-Cookie", value="secret"), dict(name="Retry-After", value="2")], opts
    ) == ({"retry-after": "2"}, "")
    assert (
        response_headers([dict(name="Retry-After", value="2")] * 2, opts)[1]
        == "native_duplicate_response_header"
    )
    assert (
        response_headers([dict(name="X-Other", value="secret")] * 3, opts)[1] == "native_header_count_limit"
    )
    opts.max_header_bytes = 128
    assert (
        response_headers([dict(name="Content-Disposition", value="x" * 129)], opts)[1]
        == "native_header_byte_limit"
    )


@pytest.mark.parametrize("case", ["scope", "write", "robots", "redirect", "budget"])
async def test_combined_response_gate_preserves_native_request_policy(tmp_path, monkeypatch, case):
    from browser_file_fixture import file_site
    import test_browser_files as existing

    fixture = file_site.__wrapped__()
    site = next(fixture)
    original = existing.request
    monkeypatch.setattr(
        existing, "request", lambda *a, **kw: original(*a, native_downloads=NativeDownloadOptions(), **kw)
    )
    try:
        await existing.test_native_download_is_guarded_before_network(site, tmp_path, case)
    finally:
        fixture.close()


@pytest.mark.parametrize("path", ["/native-policy", "/policy-frame"])
async def test_combined_response_gate_cookie_redirect_and_frames(tmp_path, monkeypatch, path):
    from browser_file_fixture import file_site
    import test_browser_files as existing

    fixture = file_site.__wrapped__()
    site = next(fixture)
    original = existing.request
    monkeypatch.setattr(
        existing, "request", lambda *a, **kw: original(*a, native_downloads=NativeDownloadOptions(), **kw)
    )
    try:
        await existing.test_native_redirect_cookie_and_frame_provenance(site, tmp_path, path)
        responses = rows(tmp_path / "ui", "native-responses")
        assert [r["status"] for r in sorted(responses, key=lambda r: r["at"])] == [302, 200]
        child = next(r for r in responses if r["status"] == 200)
        assert child["redirected_from"] in {r["id"] for r in responses}
    finally:
        fixture.close()


@pytest.mark.parametrize("damage", ["classification", "candidate", "deadline"])
async def test_resealed_native_semantic_corruption_rejected_before_network(native_site, tmp_path, damage):
    import sqlite3
    from magic_scraper.batch_spec import digest
    from magic_scraper.recipes import canonical
    from magic_scraper.ui_checkpoint import manifest as seal

    base, state = native_site
    req = options(base)
    await explore(req, tmp_path)
    kind = {"classification": "native_response", "candidate": "native_download", "deadline": "native_retry"}[
        damage
    ]
    with sqlite3.connect(tmp_path / "ui.sqlite3") as db:
        key, body = db.execute("SELECT key,body FROM entries WHERE kind=? LIMIT 1", (kind,)).fetchone()
        value = json.loads(body)
        if damage == "classification":
            value["classification"] = "accessible"
        elif damage == "candidate":
            value["response_candidates"] = ["0" * 64]
        else:
            value["not_before"] = 0
        raw = canonical(value)
        db.execute(
            "UPDATE entries SET body=?,hash=?,bytes=? WHERE kind=? AND key=?",
            (raw, digest(raw), len(raw.encode()), kind, key),
        )
        marks = {(k, v): (h, n) for k, v, h, n in db.execute("SELECT kind,key,hash,bytes FROM entries")}
        db.execute("UPDATE meta SET value=? WHERE key='manifest'", (canonical(seal(marks)),))
        db.execute(
            "UPDATE meta SET value=? WHERE key='bytes'", (canonical(sum(v[1] for v in marks.values())),)
        )
    before = dict(state["hits"])
    with pytest.raises(ValueError, match="Native"):
        await explore(req, tmp_path)
    assert before == dict(state["hits"])


async def test_root_native_failure_resumes_before_root_state_exists(native_site, tmp_path):
    base, state = native_site
    state["retry_after"] = "0"
    req = options(base)
    req.url = base + "/auto"
    first, report = await explore(req, tmp_path)
    assert first["ui_frontier_status"] == "partial" and not first["ui_states"], report["ui"]
    assert rows(tmp_path, "native-retries")[0]["key"] == "root"
    req.native_downloads.max_wait_seconds = 10
    result, report = await explore(req, tmp_path)
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    assert rows(tmp_path, "native-retries")[0]["status"] == "succeeded"


@pytest.mark.parametrize("field", ["max_responses", "max_download_events"])
async def test_native_inventory_limits_preserve_pending_branch(native_site, tmp_path, field):
    base, state = native_site
    state["retry_after"] = "0"
    req = options(base, max_wait_seconds=10, **{field: 1})
    first, report = await explore(req, tmp_path)
    assert first["ui_pending_branches"] == 1 and report["ui"]["stop_reason"] in {
        "native_response_count_budget",
        "native_download_event_budget",
    }, report["ui"]
    setattr(req.native_downloads, field, 10)
    result, report = await explore(req, tmp_path)
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    assert len(manifest(tmp_path)["records"]) == 1


@pytest.mark.parametrize("case", ["count", "bytes", "duplicate"])
async def test_incomplete_native_headers_never_shorten_unknown_cooldown(native_site, tmp_path, case):
    base, state = native_site
    native = {}
    if case == "count":
        native["max_header_count"] = 2
    elif case == "bytes":
        native["max_header_bytes"] = 128
        state["extra"] = [("Content-Encoding", "x" * 200)]
    else:
        state["extra"] = [("Retry-After", "900")]
    req = options(base, max_wait_seconds=10, **native)
    first, report = await explore(req, tmp_path)
    assert first["ui_failed_branches"] == 1 and state["hits"]["/export.csv"] == 1
    assert not report["ui"]["native_downloads"]["metadata_complete"]
    assert not rows(tmp_path, "native-retries")[0]["history"][0]["retryable"]
    before = dict(state["hits"])
    await explore(req, tmp_path)
    assert before == dict(state["hits"])


async def test_retry_disabled_keeps_response_evidence_and_known_deadline(native_site, tmp_path):
    base, state = native_site
    req = options(base, retry_http=False)
    first, report = await explore(req, tmp_path)
    assert first["ui_failed_branches"] == 1 and state["hits"]["/export.csv"] == 1
    before = dict(state["hits"])
    req.retry_failed = True
    second, report = await explore(req, tmp_path)
    assert report["ui"]["stop_reason"] == "native_retry_wait" and second["metrics"]["requests"] == 0
    assert before == dict(state["hits"])


@pytest.mark.parametrize("failures", [0, 1])
async def test_popup_download_before_target_identity_is_resolved(native_site, tmp_path, failures):
    base, state = native_site
    state.update(failures=failures, mode="auto_popup", retry_after="0")
    req = options(base, max_wait_seconds=10)
    req.url = base + "/popup-root"
    req.settle_timeout = 2
    result, report = await explore(req, tmp_path)
    assert result["ui_frontier_status"] == "exhausted", report["ui"]
    file = manifest(tmp_path)["records"][0]
    assert file["target_id"] and file["target_id"] != "root"
    response = next(r for r in rows(tmp_path, "native-responses") if r["status"] == 200)
    event = next(r for r in rows(tmp_path, "native-downloads") if r["outcome"] == "saved")
    assert response["target_id"] == event["target_id"] == file["target_id"]
    assert event["response_candidates"] == [response["id"]]
    assert result["metrics"]["requests"] == sum(state["hits"].values())
    before = dict(state["hits"])
    again, _ = await explore(req, tmp_path)
    assert again["metrics"]["requests"] == 0 and before == dict(state["hits"])
