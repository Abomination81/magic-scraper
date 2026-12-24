"""Real HTTP tests for large transfers, interruption, validators, and integrity."""

from __future__ import annotations

import hashlib
import json
import socket
import subprocess
import sys
import threading
import tracemalloc
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from filelock import FileLock

from magic_scraper.downloads import CHUNK, DownloadRequest, download, validator

BLOCK = bytes(range(256)) * 256


@pytest.mark.parametrize("etag", ['W/"weak"', "unquoted", '"one", "two"'])
def test_if_range_rejects_weak_or_invalid_etag_without_date_fallback(etag):
    assert (
        validator(
            {
                "etag": etag,
                "last-modified": "Sat, 31 Oct 2026 10:00:00 GMT",
                "date": "Sun, 01 Nov 2026 10:00:00 GMT",
            }
        )
        == {}
    )


@pytest.mark.parametrize(
    "date", ["", "invalid", "Sat, 31 Oct 2026 10:00:00 GMT", "Sat, 31 Oct 2026 10:00:59 GMT"]
)
def test_if_range_requires_evidence_of_strong_modification_date(date):
    assert validator({"last-modified": "Sat, 31 Oct 2026 10:00:00 GMT", "date": date}) == {}


def test_if_range_accepts_modification_date_with_conservative_clock_margin():
    modified = "Sat, 31 Oct 2026 10:00:00 GMT"
    assert validator({"last-modified": modified, "date": "Sat, 31 Oct 2026 10:01:00 GMT"}) == {
        "header": "last-modified",
        "value": modified,
    }


@pytest.fixture
def server():
    state = {"data": BLOCK * 48, "etag": '"v1"', "requests": [], "drop": True}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            path = self.path.split("?")[0]
            state["requests"].append(
                {"path": path, "range": self.headers.get("Range"), "if_range": self.headers.get("If-Range")}
            )
            if path == "/robots.txt":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"User-agent: *\nDisallow: /private")
                return
            if path == "/retry" and sum(r["path"] == "/retry" for r in state["requests"]) == 1:
                self.send_response(503)
                self.end_headers()
                return
            if path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:1/private")
                self.end_headers()
                return
            if path == "/rate":
                self.send_response(429)
                self.send_header("Retry-After", "60")
                self.end_headers()
                return
            if path in ("/html", "/hidden-html"):
                self.send_response(200)
                self.send_header(
                    "Content-Type", "text/html" if path == "/html" else "application/octet-stream"
                )
                self.end_headers()
                self.wfile.write(b"<html>Verify you are human</html>")
                return
            data = state["data"]
            size = 64 * 1024**2 if path == "/large" else len(data)
            offset = 0
            ranged = self.headers.get("Range")
            if ranged and self.headers.get("If-Range") == state["etag"] and path != "/ignore-range":
                offset = int(ranged.split("=")[1].split("-")[0])
                if offset >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("ETag", state["etag"])
                    self.end_headers()
                    return
                self.send_response(206)
                start = offset + 1 if path == "/wrong-range" else offset
                self.send_header("Content-Range", f"bytes {start}-{size - 1}/{size}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size - offset))
            if path != "/no-validator":
                self.send_header("ETag", state["etag"])
            if path == "/encoded":
                self.send_header("Content-Encoding", "gzip")
            self.end_headers()
            if path == "/drop" and state["drop"]:
                state["drop"] = False
                self.wfile.write(data[: CHUNK * 2])
                self.wfile.flush()
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            try:
                if path == "/large":
                    for _ in range((size - offset) // len(BLOCK)):
                        self.wfile.write(BLOCK)
                else:
                    if path == "/slow":
                        self.wfile.write(data[offset : offset + CHUNK])
                        self.wfile.flush()
                        time.sleep(0.3)
                        self.wfile.write(data[offset + CHUNK :])
                    else:
                        self.wfile.write(data[offset:])
            except (BrokenPipeError, ConnectionResetError):
                pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{httpd.server_port}", state
    httpd.shutdown()
    httpd.server_close()
    t.join()


def req(url, **kw):
    return DownloadRequest(
        url=url, allow_private=True, respect_robots=False, delay=0, timeout=2, retries=0, **kw
    )


async def test_complete_file_hash_and_idempotent_reuse(server, tmp_path):
    base, state = server
    expected = hashlib.sha256(state["data"]).hexdigest()
    request = req(base + "/file", expected_sha256=expected)
    output = tmp_path / "data.bin"
    result = await download(request, output)
    assert result["status"] == "complete" and result["bytes"] == len(state["data"])
    assert result["sha256"] == expected and result["integrity"] == "expected_sha256_verified"
    assert output.read_bytes() == state["data"] and not Path(str(output) + ".part").exists()
    again = await download(request, output)
    assert again["status"] == "complete" and again["requests_this_run"] == 0
    assert len(state["requests"]) == 1


async def test_disconnect_resumes_verified_byte_offset(server, tmp_path):
    base, state = server
    output = tmp_path / "data.bin"
    first = await download(req(base + "/drop"), output)
    assert first["status"] == "partial" and first["bytes"] == CHUNK * 2
    second = await download(req(base + "/drop"), output)
    assert second["status"] == "complete" and second["resumed_from"] == CHUNK * 2
    assert state["requests"][-1]["range"] == f"bytes={CHUNK * 2}-"
    assert state["requests"][-1]["if_range"] == '"v1"'
    assert output.read_bytes() == state["data"]


async def test_server_change_restarts_without_mixing_versions(server, tmp_path):
    base, state = server
    output = tmp_path / "data.bin"
    first = await download(req(base + "/file", transfer_budget=CHUNK * 2), output)
    assert first["status"] == "partial"
    state.update(etag='"v2"', data=b"B" * len(state["data"]))
    result = await download(req(base + "/file"), output)
    assert result["status"] == "complete" and result["restarts_this_run"] == 1
    assert output.read_bytes() == state["data"]


@pytest.mark.parametrize("path", ["/ignore-range", "/no-validator"])
async def test_unsupported_resume_restarts_safely(server, tmp_path, path):
    base, state = server
    output = tmp_path / "data.bin"
    await download(req(base + path, transfer_budget=CHUNK), output)
    result = await download(req(base + path), output)
    assert result["status"] == "complete" and result["restarts_this_run"] == 1
    assert output.read_bytes() == state["data"]


async def test_wrong_range_cannot_corrupt_existing_prefix(server, tmp_path):
    base, state = server
    output = tmp_path / "data.bin"
    await download(req(base + "/wrong-range", transfer_budget=CHUNK), output)
    part = Path(str(output) + ".part")
    before = part.read_bytes()
    result = await download(req(base + "/wrong-range"), output)
    assert result["status"] == "failed" and part.read_bytes() == before and not output.exists()


async def test_checksum_mismatch_never_publishes_final_file(server, tmp_path):
    base, _ = server
    output = tmp_path / "data.bin"
    result = await download(req(base + "/file", expected_sha256="0" * 64), output)
    assert result["status"] == "checksum_mismatch" and not output.exists()
    assert Path(result["partial_file"]).exists()


async def test_crash_tail_is_discarded_and_committed_corruption_rejected(server, tmp_path):
    base, state = server
    output = tmp_path / "data.bin"
    await download(req(base + "/file", transfer_budget=CHUNK), output)
    part = Path(str(output) + ".part")
    with part.open("ab") as f:
        f.write(b"uncommitted crash tail")
    result = await download(req(base + "/file"), output)
    assert result["status"] == "complete" and output.read_bytes() == state["data"]
    other = tmp_path / "other.bin"
    await download(req(base + "/file", transfer_budget=CHUNK), other)
    with Path(str(other) + ".part").open("r+b") as f:
        f.write(b"CORRUPTION")
    with pytest.raises(ValueError, match="checkpoint integrity"):
        await download(req(base + "/file"), other)


async def test_limits_and_rate_limit_persist_across_invocations(server, tmp_path):
    base, state = server
    result = await download(req(base + "/file", max_bytes=100), tmp_path / "small.bin")
    assert result["status"] == "size_limit" and result["bytes"] == 0
    limited = req(base + "/rate")
    first = await download(limited, tmp_path / "rate.bin")
    second = await download(limited, tmp_path / "rate.bin")
    assert first["status"] == second["status"] == "rate_limited"
    assert second["requests_this_run"] == 0
    assert sum(r["path"] == "/rate" for r in state["requests"]) == 1


@pytest.mark.parametrize("path", ["/html", "/hidden-html", "/encoded", "/redirect"])
async def test_error_or_unscoped_payload_is_not_a_successful_download(server, tmp_path, path):
    base, _ = server
    output = tmp_path / "data.bin"
    result = await download(req(base + path), output)
    assert result["status"] in ("blocked", "failed") and not output.exists()
    assert result["bytes"] == 0


async def test_robots_and_private_address_policies(server, tmp_path):
    base, state = server
    result = await download(
        DownloadRequest(url=base + "/private", allow_private=True, delay=0), tmp_path / "private.bin"
    )
    assert result["status"] == "blocked" and not any(r["path"] == "/private" for r in state["requests"])
    result = await download(DownloadRequest(url=base + "/file"), tmp_path / "public-policy.bin")
    assert result["status"] == "blocked" and result["requests_this_run"] == 0


async def test_single_writer_and_unrelated_file_protection(server, tmp_path):
    base, _ = server
    output = tmp_path / "data.bin"
    with FileLock(str(output) + ".lock"):
        result = await download(req(base + "/file"), output)
    assert result["status"] == "busy"
    output.write_bytes(b"user file")
    with pytest.raises(ValueError, match="Existing output"):
        await download(req(base + "/file"), output)
    assert output.read_bytes() == b"user file"


async def test_64mb_download_uses_bounded_python_memory(server, tmp_path, record_property):
    base, _ = server
    tracemalloc.start()
    try:
        result = await download(req(base + "/large", max_seconds=30), tmp_path / "large.bin")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result["status"] == "complete" and result["bytes"] == 64 * 1024**2
    record_property("peak_python_bytes", peak)
    record_property("download_bytes", result["bytes"])
    assert peak < 8 * 1024**2, peak
    expected = hashlib.sha256()
    for _ in range(1024):
        expected.update(BLOCK)
    assert result["sha256"] == expected.hexdigest()


def test_download_cli_writes_file_and_redacts_url(server, tmp_path):
    base, state = server
    output = tmp_path / "cli.bin"
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "magic_scraper",
            "download",
            base + "/file?api_key=SECRET",
            "--out",
            str(output),
            "--allow-private",
            "--ignore-robots",
            "--delay",
            "0",
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert run.returncode == 0, run.stderr
    result = json.loads(run.stdout)
    assert result["status"] == "complete" and output.read_bytes() == state["data"]
    assert "SECRET" not in run.stdout and "SECRET" not in Path(result["manifest_file"]).read_text()


async def test_http_retry_is_bounded_and_recovers(server, tmp_path):
    base, state = server
    request = req(base + "/retry").model_copy(update={"retries": 1})
    result = await download(request, tmp_path / "retry.bin")
    assert result["status"] == "complete" and result["requests_this_run"] == 2


async def test_deadline_preserves_partial_state(server, tmp_path):
    base, _ = server
    result = await download(req(base + "/slow", max_seconds=0.1), tmp_path / "slow.bin")
    assert result["status"] == "partial" and result["reason"] == "run_time_budget_exhausted"
    assert result["output_file"] is None and Path(result["manifest_file"]).exists()


async def test_416_finalizes_only_matching_complete_prefix(server, tmp_path):
    base, state = server
    output = tmp_path / "ready.bin"
    request = req(base + "/file")
    result = await download(request, output)
    manifest = Path(result["manifest_file"])
    receipt = json.loads(manifest.read_text())
    receipt["status"] = "partial"
    output.rename(Path(str(output) + ".part"))
    manifest.write_text(json.dumps(receipt))
    resumed = await download(request, output)
    assert resumed["status"] == "complete" and resumed["last_http_status"] == 416
    assert resumed["bytes_written_this_run"] == 0
    assert output.read_bytes() == state["data"]
