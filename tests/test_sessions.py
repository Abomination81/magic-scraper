"""Real browser -> scoped profile -> HTTP collection, expiry and repair behavior."""

import asyncio
import json
import os
import stat
import sys
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from magic_scraper.access import AccessController
from magic_scraper.downloads import DownloadRequest, download
from magic_scraper.explore import ExploreRequest, explore
from magic_scraper.harvest import HarvestRequest, harvest
from magic_scraper.models import ApiOperation, DiscoveryRequest
from magic_scraper.recipes import compile_operation
from magic_scraper.sessions import ProfileLease, PrepareSessionRequest, prepare_session
from magic_scraper.transport import Transport, classify

MARKER = "fixture-private-value-not-for-reports"


@pytest.fixture
def protected_site():
    state = {"cookie": "initial-" + MARKER, "hits": Counter(), "denied": False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send(self, code, body, kind="text/html", extra=None):
            raw = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            path = urlsplit(self.path).path
            state["hits"][path] += 1
            cookie_ok = "auth=" + state["cookie"] in self.headers.get("Cookie", "")
            bearer_ok = self.headers.get("Authorization") == "Bearer " + MARKER
            if path == "/robots.txt":
                return self.send(200, "User-agent: *\nDisallow:", "text/plain")
            if path == "/challenge":
                return self.send(200, "challenge", "application/octet-stream", {"cf-mitigated": "challenge"})
            if path == "/login":
                return self.send(200, '<title>Sign in</title><form><input type="password"></form>')
            if path == "/redirect":
                return self.send(302, "", extra={"Location": state["redirect"]})
            if path == "/file":
                if not cookie_ok or not bearer_ok:
                    return self.send(401, '{"error":"authentication required"}', "application/json")
                return self.send(200, b"protected-records\n" * 4096, "text/csv", {"ETag": '"fixture"'})
            if path.startswith("/api/"):
                if path == "/api/records" and parse_qs(urlsplit(self.path).query).get("offset") == [
                    str(state.get("expire_offset"))
                ]:
                    state.pop("expire_offset")
                    state["denied"] = True
                if not cookie_ok or not bearer_ok or state["denied"]:
                    return self.send(401, '{"error":"authentication required"}', "application/json")
                if path == "/api/records":
                    q = parse_qs(urlsplit(self.path).query)
                    start = int(q.get("offset", [0])[0])
                    limit = int(q.get("limit", [300])[0])
                    state["cookie"] = "rotated-" + str(state["hits"][path]) + MARKER
                    return self.send(
                        200,
                        json.dumps(
                            {
                                "items": [
                                    {"id": i, "name": f"record {i}"}
                                    for i in range(start, min(start + limit, 2507))
                                ],
                                "total": 2507,
                            }
                        ),
                        "application/json",
                        {"Set-Cookie": "auth=" + state["cookie"] + "; Path=/; HttpOnly; SameSite=Lax"},
                    )
                return self.send(200, '{"items":[{"id":1,"name":"verified"}]}', "application/json")
            if path == "/start":
                state["denied"] = False
                script = f"""localStorage.setItem('access','{MARKER}');sessionStorage.setItem('tab','{MARKER}');
                  const db=await new Promise((resolve,reject)=>{{const r=indexedDB.open('auth-store',1);r.onupgradeneeded=()=>r.result.createObjectStore('values');r.onsuccess=()=>resolve(r.result);r.onerror=reject}});
                  await new Promise(resolve=>{{let tx=db.transaction('values','readwrite');tx.objectStore('values').put('{MARKER}','proof');tx.oncomplete=resolve}});db.close();"""
            elif path == "/catalog":
                if not cookie_ok:
                    return self.send(302, "", extra={"Location": "/login"})
                script = f"""if(localStorage.getItem('access')!=='{MARKER}'||sessionStorage.getItem('tab')!=='{MARKER}')throw Error('storage missing');
                  const proof=await new Promise((resolve,reject)=>{{const r=indexedDB.open('auth-store');r.onsuccess=()=>{{const db=r.result;const q=db.transaction('values').objectStore('values').get('proof');q.onsuccess=()=>{{db.close();resolve(q.result)}};q.onerror=reject}};r.onerror=reject}});
                  if(proof!=='{MARKER}')throw Error('indexedDB missing');"""
            else:
                return self.send(404, "missing")
            html = (
                """<title>Private catalog fixture</title><div id="ready" hidden>Ready</div>
              <button id="records" onclick="fetch('/api/records?offset=0&limit=300',{headers:{Authorization:'Bearer '+localStorage.getItem('access')}});this.disabled=true">Show records</button>
              <script>(async()=>{"""
                + script
                + """
              const r=await fetch('/api/check',{headers:{Authorization:'Bearer '+localStorage.getItem('access')}});
              if(r.ok)document.querySelector('#ready').hidden=false;
              })()</script>"""
            )
            extra = (
                {"Set-Cookie": "auth=" + state["cookie"] + "; Path=/; HttpOnly; SameSite=Lax"}
                if path == "/start"
                else {}
            )
            self.send(200, html, extra=extra)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", state
    server.shutdown()
    server.server_close()
    thread.join()


def prepare(base, root, **kw):
    args = dict(
        url=base + "/start",
        access_profile="fixture",
        profiles_dir=str(root),
        ready_selector="#ready",
        credential_policy="legacy_origin",
        browser="chromium",
        allow_private=True,
        respect_robots=False,
        timeout=2,
        delay=0,
        max_seconds=12,
    )
    args.update(kw)
    return PrepareSessionRequest(**args)


def access(root):
    return dict(
        access_profile="fixture", profiles_dir=str(root), allow_private=True, respect_robots=False, delay=0
    )


async def test_browser_storage_api_discovery_collection_and_rotation(protected_site, tmp_path):
    base, state = protected_site
    root = tmp_path / "profiles"
    prepared = await prepare_session(prepare(base, root))
    assert prepared["status"] == "prepared" and prepared["header_origin_count"] == 1
    assert MARKER not in json.dumps(prepared)
    result, report = await explore(
        ExploreRequest(
            url=base + "/catalog",
            **access(root),
            browser="chromium",
            max_states=3,
            max_actions=3,
            max_seconds=15,
            timeout=2,
            settle_ms=50,
            settle_timeout=1,
            static_discovery=False,
        ),
        tmp_path / "explored",
    )
    assert result["ui_states"] >= 2, report["ui"]["deferred"]
    op = next(o for o in report["api_catalog"] if "/api/records" in o["url"] and o["state"] == "observed")
    recipe = compile_operation(ApiOperation.model_validate(op))
    first = await harvest(HarvestRequest(recipe=recipe, **access(root), max_pages=2), tmp_path / "job")
    assert first["records"] == 600 and first["status"] == "partial", first
    second = await harvest(HarvestRequest(recipe=recipe, **access(root)), tmp_path / "job")
    assert second["status"] == "complete" and second["records"] == 2507, second
    assert [
        json.loads(line)["id"] for line in (tmp_path / "job/records.jsonl").read_text().splitlines()
    ] == list(range(2507))
    for folder in (tmp_path / "explored", tmp_path / "job"):
        for file in folder.rglob("*.json"):
            assert MARKER not in file.read_text(), file
    assert state["hits"]["/start"] == 1
    assert stat.S_IMODE((root / "fixture.json").stat().st_mode) == 0o600


async def test_access_failure_persists_and_explicit_repair_recovers(protected_site, tmp_path):
    base, state = protected_site
    root = tmp_path / "profiles"
    await prepare_session(prepare(base, root))
    state["denied"] = True
    req = DiscoveryRequest(url=base + "/api/check", **access(root))
    t = Transport(req)
    assert (await t.get(req.url)).state == "authentication_required"
    await t.close()
    hits = state["hits"]["/api/check"]
    t = Transport(req)
    assert (await t.get(req.url)).state == "authentication_required"
    await t.close()
    assert state["hits"]["/api/check"] == hits
    repaired = await prepare_session(prepare(base, root))
    assert repaired["access"] == {}
    t = Transport(req)
    assert (await t.get(req.url)).state == "accessible"
    await t.close()


async def test_failed_repair_preserves_saved_profile(protected_site, tmp_path):
    base, _ = protected_site
    root = tmp_path / "profiles"
    await prepare_session(prepare(base, root))
    before = (root / "fixture.json").read_bytes()
    with pytest.raises(ValueError, match="Session preparation failed"):
        await prepare_session(prepare(base, root, ready_selector="#never-present", max_seconds=1))
    assert before == (root / "fixture.json").read_bytes()


async def test_profile_download_and_wrong_identity_resume_rejected(protected_site, tmp_path):
    base, _ = protected_site
    root = tmp_path / "profiles"
    await prepare_session(prepare(base, root))
    result = await download(DownloadRequest(url=base + "/file", **access(root)), tmp_path / "protected.csv")
    assert result["status"] == "complete", result
    assert (tmp_path / "protected.csv").read_bytes() == b"protected-records\n" * 4096
    with pytest.raises(ValueError, match="identity changed"):
        await download(
            DownloadRequest(url=base + "/file", allow_private=True, respect_robots=False),
            tmp_path / "protected.csv",
        )


async def test_profile_blocks_cross_port_redirect_credentials(protected_site, tmp_path):
    base, state = protected_site
    root = tmp_path / "profiles"
    await prepare_session(prepare(base, root))
    state["redirect"] = "http://127.0.0.1:1/steal"
    t = Transport(DiscoveryRequest(url=base + "/redirect", allowed_hosts=["127.0.0.1:1"], **access(root)))
    try:
        result = await t.get(base + "/redirect")
        assert result.state == "out_of_scope"
        assert t.requests == 1
    finally:
        await t.close()


async def test_profile_locks_expiry_permissions_and_secret_free_cli(protected_site, tmp_path):
    base, _ = protected_site
    root = tmp_path / "profiles"
    await prepare_session(prepare(base, root))
    lease = ProfileLease("fixture", root)
    with pytest.raises(ValueError, match="busy"):
        ProfileLease("fixture", root)
    lease.data["expires_at"] = time.time() - 1
    lease.dirty = True
    lease.close()
    with pytest.raises(ValueError, match="expired"):
        ProfileLease("fixture", root)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "magic_scraper",
        "inspect-session",
        "fixture",
        "--profiles-dir",
        str(root),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode == 0, stderr.decode()
    assert json.loads(stdout)["status"] == "expired" and MARKER not in stdout.decode()
    if os.name != "nt":
        (root / "fixture.json").chmod(0o644)
        with pytest.raises(ValueError, match="private permissions"):
            ProfileLease("fixture", root, allow_expired=True)


def test_cookie_selection_preserves_host_path_secure_and_partition_rules(tmp_path):
    lease = ProfileLease("cookies", tmp_path / "profiles", create=True)
    lease.data = {
        "schema_version": 1,
        "id": "test",
        "revision": 0,
        "origins": ["https://a.example.test", "https://b.a.example.test", "http://a.example.test"],
        "expires_at": time.time() + 60,
        "storage": {"cookies": [], "origins": []},
    }

    def cookie(name, domain, path="/", **kw):
        return dict(
            name=name,
            value=MARKER,
            domain=domain,
            path=path,
            expires=-1,
            secure=False,
            httpOnly=False,
            sameSite="Lax",
            **kw,
        )

    lease.data["storage"]["cookies"] = [
        cookie("host", "a.example.test"),
        cookie("domain", ".a.example.test"),
        cookie("path", "a.example.test", "/api"),
        cookie("secure", "a.example.test"),
        cookie("partition", "a.example.test", partitionKey="https://elsewhere.test"),
    ]
    lease.data["storage"]["cookies"][3]["secure"] = True
    jar = httpx.Cookies().jar
    lease.seed_cookies(jar)
    assert lease.http_headers("https://b.a.example.test/", jar)["Cookie"] == "domain=" + MARKER
    headers = lease.http_headers("http://a.example.test/apix", jar)["Cookie"]
    assert "secure=" not in headers and "path=" not in headers and "partition=" not in headers
    assert "path=" in lease.http_headers("https://a.example.test/api/items", jar)["Cookie"]
    lease.update_http_cookies(jar)
    assert not next(c for c in lease.data["storage"]["cookies"] if c["name"] == "host")["httpOnly"]
    lease.close()


def test_access_classification_and_cooldown_do_not_assume_public_assets_repair_login():
    assert classify(200, "", "text/plain", {"cf-mitigated": "challenge"}) == "challenge"
    assert (
        classify(200, '<title>Login</title><input type="password">', "text/html") == "authentication_required"
    )
    assert (
        classify(200, '<title>Catalog</title><template><input type="password"></template>', "text/html")
        == "accessible"
    )
    a = AccessController()
    a.observe("https://example.com/api", "authentication_required")
    a.observe("https://example.com/style.css", "accessible")
    assert a.gate("https://example.com/api") == "authentication_required"
    assert a.gate("https://example.com/public-catalog") == ""
    a.observe("https://other.test/api", "rate_limited", {"retry-after": "60"})
    assert a.gate("https://other.test/api") == "rate_limited"


async def test_header_only_challenge_is_not_downloaded(protected_site, tmp_path):
    base, _ = protected_site
    result = await download(
        DownloadRequest(url=base + "/challenge", allow_private=True, respect_robots=False, delay=0),
        tmp_path / "challenge.bin",
    )
    assert result["status"] == "blocked" and result["reason"] == "access:challenge"
    assert not (tmp_path / "challenge.bin").exists()


async def test_mid_job_auth_expiry_repairs_without_losing_records(protected_site, tmp_path):
    base, state = protected_site
    root = tmp_path / "profiles"
    await prepare_session(prepare(base, root))
    state["expire_offset"] = 600
    request = HarvestRequest(recipe={"url": base + "/api/records?offset=0&limit=300"}, **access(root))
    first = await harvest(request, tmp_path / "job")
    assert first["records"] == 600 and first["reason"] == "fetch:authentication_required", first
    before = state["hits"]["/api/records"]
    held = await harvest(request, tmp_path / "job")
    assert held["records"] == 600 and state["hits"]["/api/records"] == before
    assert held["status"] == "partial"
    await prepare_session(prepare(base, root))
    resumed = await harvest(request, tmp_path / "job")
    assert resumed["records"] == 2507 and resumed["status"] == "complete", resumed
    with pytest.raises(ValueError, match="identity changed"):
        await harvest(request.model_copy(update={"access_profile": None}), tmp_path / "job")


async def test_cli_prepares_profile_and_refuses_credentials_in_actions(protected_site, tmp_path):
    base, _ = protected_site
    root = tmp_path / "profiles"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "magic_scraper",
        "prepare-session",
        base + "/start",
        "--profile",
        "fixture",
        "--profiles-dir",
        str(root),
        "--ready-selector",
        "#ready",
        "--browser",
        "chromium",
        "--allow-private",
        "--ignore-robots",
        "--delay",
        "0",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode == 0, stderr.decode()
    assert json.loads(stdout)["status"] == "prepared" and MARKER not in stdout.decode()
    with pytest.raises(ValueError, match="headed browser"):
        await prepare_session(
            prepare(
                base,
                root,
                url=base + "/login",
                actions=[{"kind": "fill", "selector": "input", "value": "not-a-real-password"}],
            )
        )
