"""Real paginated Hub/CDN fixtures, source hashes, profile boundaries, and process resume."""

import asyncio
import hashlib
import json
import sqlite3
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

import pytest
from filelock import FileLock

from magic_scraper.hub import HubRequest, harvest_hub
from magic_scraper.sessions import PrepareSessionRequest, prepare_session

COMMIT = "a" * 40
MARKER = "hub-fixture-private-marker"


def git_hash(data):
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


@pytest.fixture
def hub_site():
    payloads = {
        "README.md": b"This is the pinned dataset.\n",
        "empty.txt": b"",
        "data/one.bin": bytes(range(256)) * 768,
        "data/unicode é.bin": b"DATA" * 20_000,
    }
    entries = [{"type": "directory", "path": "data", "oid": "1" * 40}]
    for path, data in payloads.items():
        value = {"type": "file", "path": path, "size": len(data), "oid": git_hash(data)}
        if path.startswith("data/"):
            value.update(
                oid=git_hash(b"pointer " + path.encode()),
                lfs={"oid": hashlib.sha256(data).hexdigest(), "size": len(data), "pointerSize": 132},
                xetHash="f" * 64,
            )
        entries.append(value)
    state = {
        "calls": [],
        "cdn_calls": [],
        "head": COMMIT,
        "mode": "normal",
        "auth": False,
        "tokens": {"org/demo": MARKER, "org/other": MARKER + "-other"},
        "headers": [],
        "expire_phase": "",
        "repeat_expiry": False,
        "cache_mode": "",
        "expire_cdn_once": False,
        "entries": entries,
        "payloads": payloads,
        "signed": 0,
        "slow": False,
        "started": threading.Event(),
        "release": threading.Event(),
    }

    class CDN(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            u = urlsplit(self.path)
            state["cdn_calls"].append(
                {
                    "path": u.path,
                    "range": self.headers.get("Range"),
                    "cookie": self.headers.get("Cookie"),
                    "authorization": self.headers.get("Authorization"),
                }
            )
            if u.path == "/robots.txt":
                raw = b"User-agent: *\nDisallow:\n"
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            path = unquote(u.path.removeprefix("/content/"))
            if state["expire_cdn_once"]:
                state["expire_cdn_once"] = False
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            raw = payloads[path]
            state["started"].set()
            if state["slow"]:
                state["release"].wait(15)
            if state["mode"] == "lfs_corrupt":
                raw = raw[:-1] + bytes([raw[-1] ^ 1])
            start = int(self.headers.get("Range", "bytes=0-").split("=")[1].split("-")[0])
            self.send_response(206 if start else 200)
            if start:
                self.send_header("Content-Range", f"bytes {start}-{len(raw) - 1}/{len(raw)}")
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("ETag", '"stable-file"')
            self.send_header("Content-Length", str(len(raw) - start))
            self.end_headers()
            try:
                self.wfile.write(raw[start:])
            except (BrokenPipeError, ConnectionResetError):
                pass

    cdn = ThreadingHTTPServer(("127.0.0.1", 0), CDN)
    cdn_thread = threading.Thread(target=cdn.serve_forever, daemon=True)
    cdn_thread.start()
    state["cdn"] = f"http://127.0.0.1:{cdn.server_port}"

    class Hub(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send(self, value, kind="application/json", status=200, headers=None):
            raw = value if isinstance(value, bytes) else json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(raw)))
            for key, val in (headers or {}).items():
                self.send_header(key, val)
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            u = urlsplit(self.path)
            q = parse_qs(u.query)
            state["calls"].append(self.path)
            state["headers"].append((u.path, self.headers.get("Authorization"), self.headers.get("Cookie")))
            repo = "org/other" if "/org/other/" in u.path else "org/demo"
            if u.path == "/robots.txt":
                return self.send(b"User-agent: *\nDisallow:\n", "text/plain")
            if u.path == "/catalog" and "catalog" in state:
                return self.send(state["catalog"].encode(), "text/html")
            if u.path == "/prepare":
                repo = q.get("repo", ["org/demo"])[0]
                return self.send(
                    (
                        "<html><script>fetch('/api/datasets/"
                        + repo
                        + "/revision/main?expand=sha',{headers:{Authorization:'Bearer "
                        + state["tokens"][repo]
                        + "'}}).then(()=>{document.body.innerHTML='<b id=ready>ready</b>'})</script></html>"
                    ).encode(),
                    "text/html",
                    headers={"Set-Cookie": "session=" + MARKER + "; Path=/; HttpOnly; SameSite=Lax"},
                )
            if (
                state["expire_phase"] == "tree"
                and "/tree/" in u.path
                and q.get("cursor") == ["2"]
                or state["expire_phase"] == "file"
                and "/resolve/" in u.path
            ):
                state["tokens"][repo] += "-renewed"
                if not state["repeat_expiry"]:
                    state["expire_phase"] = ""
            if state["auth"] and (
                self.headers.get("Authorization") != "Bearer " + state["tokens"][repo]
                or "session=" + MARKER not in self.headers.get("Cookie", "")
            ):
                return self.send({"error": "login required"}, status=401)
            if "/revision/" in u.path:
                if state["mode"] == "invalid_json":
                    return self.send(b"{invalid-json")
                return self.send({"sha": state["head"]})
            if "/tree/" in u.path:
                if state["mode"] == "auth_error":
                    return self.send({"error": "token expired"}, status=401)
                if state["mode"] == "rate":
                    return self.send({"error": "wait"}, status=429, headers={"Retry-After": "60"})
                offset, limit = int(q.get("cursor", [0])[0]), int(q.get("limit", [2])[0])
                values = json.loads(json.dumps(state["entries"]))
                if state["mode"] == "tree_change" and state["cdn_calls"]:
                    values[1]["oid"] = "c" * 40
                if state["mode"] == "bad_path":
                    values[0]["path"] = "../outside"
                if state["mode"] == "bad_lfs":
                    values[-1]["lfs"]["size"] += 1
                page = values[offset : offset + limit]
                if state["mode"] == "duplicate" and offset:
                    page[0] = values[0]
                headers = {}
                if offset + limit < len(values):
                    cursor = offset + limit
                    next_url = f"http://127.0.0.1:{self.server.server_port}{u.path}?" + urlencode(
                        {"recursive": "true", "expand": "false", "limit": limit, "cursor": cursor}
                    )
                    if state["mode"] == "loop":
                        next_url = f"http://127.0.0.1:{self.server.server_port}" + self.path
                    if state["mode"] == "external":
                        next_url = state["cdn"] + "/outside?cursor=2&recursive=true"
                    if state["mode"] == "wrong_commit":
                        next_url = next_url.replace(COMMIT, "b" * 40)
                    headers["Link"] = f'<{next_url}>; rel="next"'
                    if state["mode"] == "malformed":
                        headers["Link"] = "broken-next-link"
                    if state["mode"] == "empty_page":
                        page = []
                return self.send(page, headers=headers)
            if "/resolve/" in u.path:
                _, rest = u.path.split("/resolve/", 1)
                commit, path = rest.split("/", 1)
                path = unquote(path)
                if commit != COMMIT:
                    return self.send({"error": "wrong commit"}, status=404)
                if state["cache_mode"] and not path.startswith("data/"):
                    selected_repo = "org/other" if state["cache_mode"] == "foreign" else repo
                    target = f"/api/resolve-cache/datasets/{selected_repo}/{commit}/{path}?" + urlencode(
                        {"download": "true", "etag": '"' + git_hash(payloads[path]) + '"'}
                    )
                    return self.send(b"", status=307, headers={"Location": target})
                if path.startswith("data/"):
                    state["signed"] += 1
                    return self.send(
                        b"",
                        status=302,
                        headers={
                            "Location": state["cdn"]
                            + "/content/"
                            + path.replace(" ", "%20")
                            + f"?Expires={state['signed']}&signature=fixture"
                        },
                    )
                raw = payloads[path]
                if state["mode"] == "git_corrupt" and raw:
                    raw = raw[:-1] + b"!"
                return self.send(raw, "text/plain", headers={"ETag": '"git-file"'})
            if "/api/resolve-cache/" in u.path:
                path = unquote(u.path.split(COMMIT + "/", 1)[1])
                return self.send(payloads[path], "text/plain", headers={"ETag": '"git-file"'})
            return self.send({"error": "missing"}, status=404)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Hub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        state["release"].set()
        server.shutdown()
        cdn.shutdown()
        server.server_close()
        cdn.server_close()
        thread.join()
        cdn_thread.join()


def request(base, state, **kw):
    values = {
        "repo_id": "org/demo",
        "hub_url": base,
        "allow_private": True,
        "delay": 0,
        "page_size": 2,
        "anonymous_redirect_hosts": [urlsplit(state["cdn"]).netloc],
    }
    values.update(kw)
    return HubRequest(**values)


def records(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


async def test_pins_revision_resumes_pages_files_and_verifies_both_hash_types(hub_site, tmp_path):
    base, state = hub_site
    out = tmp_path / "out"
    first = await harvest_hub(request(base, state, max_pages_per_run=1), out)
    assert first["phase"] == "initial" and first["initial_inventory"]["entries"] == 2
    state["head"] = "b" * 40
    second = await harvest_hub(request(base, state, max_files_per_run=1), out)
    assert second["phase"] == "download" and second["commit"] == COMMIT
    final = await harvest_hub(request(base, state), out)
    assert (
        final["accepted"] and final["selected_files"] == 4 and final["verification_inventory"]["pages"] == 3
    )
    checks = records(out / "content-verification.jsonl")
    assert {r["algorithm"] for r in checks} == {"git-sha1", "sha256"} and all(r["matches"] for r in checks)
    for row in checks:
        assert Path(row["file"]).read_bytes() == state["payloads"][row["path"]]
    before = len(state["calls"]) + len(state["cdn_calls"])
    reuse = await harvest_hub(request(base, state), out)
    assert (
        reuse["accepted"]
        and reuse["requests_this_run"] == 0
        and before == len(state["calls"]) + len(state["cdn_calls"])
    )


async def test_signed_cdn_refresh_preserves_range_resume(hub_site, tmp_path):
    base, state = hub_site
    out = tmp_path / "out"
    first = await harvest_hub(request(base, state, include=["data/one.bin"], max_total_bytes=50_000), out)
    assert not first["accepted"] and first["batch"]["states"] == {"partial": 1}
    final = await harvest_hub(request(base, state, include=["data/one.bin"]), out)
    assert final["accepted"] and any(r["range"] for r in state["cdn_calls"])
    assert state["signed"] == 2


async def test_profile_credentials_never_reach_anonymous_cdn(hub_site, tmp_path):
    base, state = hub_site
    state["auth"] = True
    profiles = tmp_path / "profiles"
    prepared = await prepare_session(
        PrepareSessionRequest(
            url=base + "/prepare",
            access_profile="hub",
            profiles_dir=str(profiles),
            credential_policy="legacy_origin",
            ready_selector="#ready",
            browser="chromium",
            allow_private=True,
            delay=0,
        )
    )
    assert prepared["status"] == "prepared"
    req = request(base, state, access_profile="hub", profiles_dir=str(profiles))
    done = await harvest_hub(req, tmp_path / "out")
    assert done["accepted"] and state["cdn_calls"]
    assert all(not r["cookie"] and not r["authorization"] for r in state["cdn_calls"])
    assert MARKER not in json.dumps(done)
    with pytest.raises(ValueError, match="contract changed"):
        await harvest_hub(request(base, state), tmp_path / "out")


@pytest.mark.parametrize(
    "mode",
    ["loop", "external", "wrong_commit", "malformed", "empty_page", "duplicate", "bad_path", "bad_lfs"],
)
async def test_bad_pagination_and_entries_cannot_finish(hub_site, tmp_path, mode):
    base, state = hub_site
    state["mode"] = mode
    result = await harvest_hub(request(base, state), tmp_path)
    assert not result["accepted"] and result["phase"] == "initial" and result["reason"]
    assert not state["cdn_calls"]


@pytest.mark.parametrize("mode", ["git_corrupt", "lfs_corrupt", "tree_change"])
async def test_source_hash_or_pinned_tree_mismatch_rejects_acceptance(hub_site, tmp_path, mode):
    base, state = hub_site
    state["mode"] = mode
    done = await harvest_hub(request(base, state), tmp_path)
    assert not done["accepted"]
    if mode == "git_corrupt":
        assert done["status"] == "checksum_mismatch" and done["content_verification"]["mismatches"] == 1
    elif mode == "tree_change":
        assert done["status"] == "source_changed"
    else:
        assert done["batch"]["states"]["checksum_mismatch"] == 2


async def test_filters_are_bound_and_no_match_is_explicit(hub_site, tmp_path):
    base, state = hub_site
    out = tmp_path / "selected"
    done = await harvest_hub(request(base, state, include=["data/*"], exclude=["*one.bin"]), out)
    assert done["accepted"] and done["selected_files"] == 1
    assert records(out / "content-verification.jsonl")[0]["path"] == "data/unicode é.bin"
    with pytest.raises(ValueError, match="contract changed"):
        await harvest_hub(request(base, state), out)
    empty = await harvest_hub(request(base, state, include=["*.absent"]), tmp_path / "empty")
    assert not empty["accepted"] and empty["reason"] == "no_files_match_selection"


async def test_budget_limits_resume_and_import_page_rollback(hub_site, tmp_path):
    base, state = hub_site
    out = tmp_path / "out"
    limited = await harvest_hub(request(base, state, max_entries=3), out)
    assert limited["initial_inventory"]["entries"] == 2 and not limited["accepted"]
    assert (await harvest_hub(request(base, state), out))["accepted"]
    with FileLock(out / "hub.lock"):
        assert (await harvest_hub(request(base, state), out))["status"] == "busy"


@pytest.mark.parametrize("change", ["entry", "cursor", "verification", "payload"])
async def test_local_corruption_is_rejected_before_network(hub_site, tmp_path, change):
    base, state = hub_site
    assert (await harvest_hub(request(base, state), tmp_path))["accepted"]
    before = len(state["calls"]) + len(state["cdn_calls"])
    if change == "payload":
        check = records(tmp_path / "content-verification.jsonl")[0]
        Path(check["file"]).write_bytes(b"WRONG")
    else:
        with sqlite3.connect(tmp_path / "hub.sqlite3") as db:
            if change == "entry":
                db.execute("UPDATE entries SET body='{}' WHERE path='README.md'")
            elif change == "cursor":
                db.execute("UPDATE meta SET value='{}' WHERE key='initial'")
            else:
                db.execute("DELETE FROM pages WHERE phase='verify'")
    with pytest.raises((ValueError, KeyError)):
        await harvest_hub(request(base, state), tmp_path)
    assert before == len(state["calls"]) + len(state["cdn_calls"])


async def test_profile_http_updates_do_not_clear_authentication_stop(hub_site, tmp_path):
    base, state = hub_site
    state["auth"] = True
    profiles = tmp_path / "profiles"
    await prepare_session(
        PrepareSessionRequest(
            url=base + "/prepare",
            access_profile="hub",
            profiles_dir=str(profiles),
            credential_policy="legacy_origin",
            ready_selector="#ready",
            browser="chromium",
            allow_private=True,
            delay=0,
        )
    )
    req = request(base, state, access_profile="hub", profiles_dir=str(profiles))
    out = tmp_path / "out"
    state["mode"] = "auth_error"
    first = await harvest_hub(req, out)
    assert first["reason"] == "fetch:authentication_required"
    state["mode"] = "normal"
    before = len(state["calls"])
    second = await harvest_hub(req, out)
    assert not second["accepted"] and second["requests_this_run"] == 0 and before == len(state["calls"])
    assert (await harvest_hub(req.model_copy(update={"retry_failed": True}), out))["accepted"]


async def test_process_termination_keeps_pinned_generation(hub_site, tmp_path):
    base, state = hub_site
    state["slow"] = True
    spec = tmp_path / "request.json"
    spec.write_text(request(base, state).model_dump_json())
    out = tmp_path / "out"
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "magic_scraper",
        "harvest-hub",
        "--spec",
        str(spec),
        "--out",
        str(out),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert await asyncio.to_thread(state["started"].wait, 12)
        proc.kill()
        await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.communicate()
        state["slow"] = False
        state["release"].set()
    state["head"] = "b" * 40
    done = await harvest_hub(request(base, state), out)
    assert done["accepted"] and done["commit"] == COMMIT


async def test_anonymous_cdn_requires_explicit_host_and_can_resume_after_grant(hub_site, tmp_path):
    base, state = hub_site
    first = await harvest_hub(request(base, state, anonymous_redirect_hosts=[]), tmp_path)
    assert not first["accepted"] and first["batch"]["states"]["blocked"] == 2
    assert state["cdn_calls"] == []
    blocked = [row for row in records(tmp_path / "downloads/files.jsonl") if row["status"] == "blocked"]
    assert all(row["result"]["last_redirect_origin"] == state["cdn"] for row in blocked)
    assert (await harvest_hub(request(base, state, retry_failed=True), tmp_path))["accepted"]


async def test_expired_run_budget_cannot_reuse_stale_acceptance(hub_site, tmp_path):
    base, state = hub_site
    assert (await harvest_hub(request(base, state), tmp_path))["accepted"]
    stopped = await harvest_hub(request(base, state, max_seconds=0.1), tmp_path)
    assert not stopped["accepted"] and stopped["reason"] == "request_byte_or_time_budget_exhausted"
