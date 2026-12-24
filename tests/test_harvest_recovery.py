"""Process and network failures at real generic HTTP page boundaries."""

import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from magic_scraper.harvest import HarvestRequest, harvest
from magic_scraper.recipes import CollectionRecipe


ROWS = [{"id": i, "name": f"café {i}"} for i in range(6)]
# The source repeats one stable key across the first two pages.
PAGES = {"": (ROWS[:2], "middle"), "middle": (ROWS[1:4], "last"), "last": (ROWS[4:], None)}


@pytest.fixture
def source():
    class Source:
        hits = []
        stall = None
        disconnect = None
        short = False
        streaming = threading.Event()
        release = threading.Event()

    site = Source()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            cursor = parse_qs(urlsplit(self.path).query).get("cursor", [""])[0]
            site.hits.append(cursor)
            rows, following = PAGES[cursor]
            if site.short and cursor == "last":
                rows = rows[:-1]
            payload = json.dumps({"data": rows, "next_cursor": following, "total": len(ROWS)}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if cursor in (site.stall, site.disconnect):
                self.wfile.write(payload[: len(payload) // 2])
                self.wfile.flush()
                if cursor == site.stall:
                    site.streaming.set()
                    site.release.wait(20)
                self.close_connection = True
                return
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        site.url = f"http://127.0.0.1:{server.server_port}/rows"
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield site
        finally:
            site.release.set()
            server.shutdown()
            thread.join()


@pytest.fixture
def cli(source, tmp_path):
    command = [
        sys.executable,
        "-m",
        "magic_scraper",
        "harvest",
        source.url,
        "--adapter",
        "generic",
        "--key",
        "/id",
        "--allow-private",
        "--ignore-robots",
        "--delay",
        "0",
        "--out",
        str(tmp_path / "job"),
    ]
    env = dict(os.environ, HOME=str(tmp_path), PYTHONPATH=str(Path(__file__).resolve().parents[1]))

    def start(*args):
        return subprocess.Popen(
            [*command, *args],
            cwd=tmp_path,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    return start


def run(process, expected_exit):
    try:
        stdout, stderr = process.communicate(timeout=20)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=5)
    assert process.returncode == expected_exit, stdout + stderr
    if expected_exit == 3:
        assert not stdout
        return stderr
    return json.loads(stdout)


def checkpoint(job, count):
    with closing(sqlite3.connect(job / "job.sqlite3")) as db:
        state = json.loads(db.execute("SELECT value FROM meta WHERE key='state'").fetchone()[0])
        records = db.execute("SELECT ordinal,body FROM records ORDER BY ordinal").fetchall()
        assert state["page_count"] == db.execute("SELECT COUNT(*) FROM pages").fetchone()[0]
    assert state["row_count"] == count
    assert [(n, json.loads(body)) for n, body in records] == list(enumerate(ROWS[:count], 1))
    return state


def check_export(job, report, count):
    assert json.loads((job / "job.json").read_text()) == report
    data = (job / "records.jsonl").read_bytes()
    assert [json.loads(line) for line in data.splitlines()] == ROWS[:count]
    assert report["records"] == count
    assert report["artifacts"]["dataset"]["sha256"] == hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("stop", [signal.SIGKILL, signal.SIGINT])
def test_restart_after_signal_during_response(source, cli, tmp_path, stop):
    job = tmp_path / "job"
    first = run(cli("--max-pages", "1"), 2)
    assert first["status"] == "partial"
    source.stall = "last"
    process = cli()
    try:
        assert source.streaming.wait(15), process.poll()
        process.send_signal(stop)
        process.communicate(timeout=5)
        assert process.returncode == -stop
    finally:
        source.stall = None
        source.release.set()
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=5)

    # SQLite advanced one page beyond the previous, still valid export.
    check_export(job, first, 2)
    state = checkpoint(job, 4)
    assert state["status"] == "partial" and state["page_count"] == 2
    assert state["next_url"] == source.url + "?cursor=last"
    if stop == signal.SIGINT:
        assert state["reason"] == "interrupted"

    source.hits.clear()
    result = run(cli(), 0)
    assert source.hits == ["", "last"]
    assert result["status"] == "complete" and result["pages_this_run"] == 1
    assert result["duplicates"] == 1 and result["resume_anchor_checks"] == 2
    assert checkpoint(job, 6)["next_url"] is None
    check_export(job, result, 6)


@pytest.mark.parametrize("short", [False, True])
def test_disconnect_then_restart_keeps_only_complete_pages(source, cli, tmp_path, short):
    job = tmp_path / "job"
    source.disconnect = "middle"
    result = run(cli(), 2)
    assert result["status"] == "partial" and result["reason"] == "fetch:network_error"
    assert result["pages"] == 1 and result["coverage"] == "partial"
    check_export(job, result, 2)
    state = checkpoint(job, 2)
    assert state["failure_count"] == 1 and state["next_url"] == source.url + "?cursor=middle"

    source.disconnect = None
    source.short = short
    source.hits.clear()
    remaining = result["retry_after_at"] - time.time()
    assert remaining < 2
    if remaining > 0:
        time.sleep(remaining)
    resumed = run(cli(), 2 if short else 0)
    assert source.hits == ["", "middle", "last"]
    assert resumed["status"] == ("incomplete" if short else "complete")
    assert resumed["reason"] == ("record_count_mismatch" if short else "")
    assert resumed["duplicates"] == 1 and resumed["next_url"] is None
    count = 5 if short else 6
    assert checkpoint(job, count)["failure_count"] == 0
    check_export(job, resumed, count)


@pytest.fixture
def collection(source):
    return HarvestRequest(
        recipe=CollectionRecipe(url=source.url, adapter="generic", key_paths=["/id"]),
        allow_private=True,
        respect_robots=False,
        delay=0,
        max_pages=1,
    )


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param("DELETE FROM meta WHERE key='anchor'", id="missing-anchor"),
        pytest.param(
            "UPDATE meta SET value=replace(value,'cursor=middle','cursor=last') WHERE key='state'",
            id="cursor",
        ),
        pytest.param("UPDATE records SET ordinal=10 WHERE ordinal=1", id="ordinal"),
        pytest.param("UPDATE pages SET added=1 WHERE number=1", id="receipt"),
        pytest.param("UPDATE records SET body='{}' WHERE ordinal=1", id="record"),
        pytest.param("UPDATE records SET key='bad' WHERE ordinal=2", id="deduplication-key"),
        pytest.param("UPDATE meta SET value='null' WHERE key='state'", id="null-state"),
    ],
)
async def test_corrupt_checkpoint_refused_before_http_or_export(source, collection, tmp_path, damage):
    job = tmp_path / "job"
    first = await harvest(collection, job)
    assert first["status"] == "partial"
    with closing(sqlite3.connect(job / "job.sqlite3")) as db, db:
        db.execute(damage)
        saved = db.execute("SELECT value FROM meta WHERE key='state'").fetchone()

    source.hits.clear()
    with pytest.raises(ValueError, match="checkpoint|integrity|receipt"):
        await harvest(collection, job)
    assert source.hits == []
    with closing(sqlite3.connect(job / "job.sqlite3")) as db:
        assert db.execute("SELECT value FROM meta WHERE key='state'").fetchone() == saved
    check_export(job, first, 2)


async def test_resume_legacy_job_without_continuation_hash(source, collection, tmp_path):
    job = tmp_path / "job"
    first = await harvest(collection, job)
    assert first["status"] == "partial"
    with closing(sqlite3.connect(job / "job.sqlite3")) as db, db:
        db.execute("DELETE FROM meta WHERE key='continuation_hash'")
    collection.max_pages = 2
    result = await harvest(collection, job)
    assert result["status"] == "complete" and result["duplicates"] == 1
    check_export(job, result, 6)


async def test_completed_replay_cannot_hide_an_incomplete_count(source, collection, tmp_path):
    job = tmp_path / "job"
    source.short = True
    collection.max_pages = 3
    first = await harvest(collection, job)
    assert first["status"] == "incomplete"
    with closing(sqlite3.connect(job / "job.sqlite3")) as db, db:
        db.execute("UPDATE meta SET value=replace(value,'incomplete','complete') WHERE key='state'")
    source.hits.clear()
    with pytest.raises(ValueError, match="terminal collection checkpoint"):
        await harvest(collection, job)
    assert not source.hits
    check_export(job, first, 5)


async def test_cli_refuses_damaged_retry_state(source, collection, cli, tmp_path):
    job = tmp_path / "job"
    first = await harvest(collection, job)
    with closing(sqlite3.connect(job / "job.sqlite3")) as db, db:
        db.execute(
            "UPDATE meta SET value=replace(value,'retry_after_at','missing_retry_time') WHERE key='state'"
        )
    source.hits.clear()
    error = run(cli(), 3)
    assert "Invalid collection checkpoint state" in error and "Traceback" not in error
    assert not source.hits
    check_export(job, first, 2)
