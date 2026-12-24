"""Independent request credentials, transactional probes and real browser renewal."""

import asyncio
import copy
import json
import stat
import threading
import time
from collections import Counter
from http.cookiejar import CookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from magic_scraper.access import AccessController
from magic_scraper.browser import ingest_exchange
from magic_scraper.captures import CaptureCompileRequest, canonical_collection, compile_capture
from magic_scraper.credentials import request_context
from magic_scraper.discovery import Discovery
from magic_scraper.harvest import HarvestRequest, harvest
from magic_scraper.models import DiscoveryRequest
from magic_scraper.recipes import CollectionRecipe, compile_operation, recipe_identity
from magic_scraper.session_probe import SessionProbe
from magic_scraper.sessions import PrepareSessionRequest, ProfileLease, prepare_session
from magic_scraper.transport import Transport

BASE = "https://session.test"
PRIVATE = "synthetic-private-fixture-value"


def new_profile(tmp_path, *, base=BASE, policy="scoped"):
    lease = ProfileLease("fixture", tmp_path / "profiles", create=True)
    lease.data = dict(
        schema_version=1,
        id="stable-fixture-profile",
        revision=0,
        origins=[base],
        storage={"cookies": [], "origins": []},
        tab_storage={},
        headers={},
        expires_at=time.time() + 3600,
        access={},
        credential_policy=policy,
    )
    lease.dirty = True
    return lease


def test_paths_bodies_pagination_and_renewal_are_separate(tmp_path):
    p = new_profile(tmp_path)
    try:
        a = p.observe_headers(BASE + "/a?offset=0&limit=10", {"Authorization": PRIVATE + "-a"})
        b = p.observe_headers(BASE + "/b", {"Authorization": PRIVATE + "-b"})
        assert a != b
        assert (
            p.http_headers(BASE + "/a?offset=20&limit=10", CookieJar(), access_binding=a)["authorization"]
            == PRIVATE + "-a"
        )
        assert p.http_headers(BASE + "/b", CookieJar())["authorization"] == PRIVATE + "-b"
        assert "authorization" not in p.http_headers(BASE + "/unknown", CookieJar())
        refs = []
        for tenant in ("north", "south"):
            body = {"tenant": tenant, "offset": 0, "limit": 2}
            ref = p.observe_headers(BASE + "/query", {"Authorization": PRIVATE + tenant}, "POST", body)
            refs.append(ref)
            body["offset"] = 2
            assert (
                p.http_headers(BASE + "/query", CookieJar(), "POST", body, ref)["authorization"]
                == PRIVATE + tenant
            )
        assert refs[0] != refs[1]
        with pytest.raises(ValueError, match="differs"):
            p.http_headers(BASE + "/b", CookieJar(), access_binding=a)
        with pytest.raises(ValueError, match="origin grants"):
            p.http_headers("https://cdn.test/a", CookieJar(), access_binding=a)
        with pytest.raises(ValueError, match="prepare and verify"):
            p.observe_headers(BASE + "/b", {"Authorization": "changed"})
        assert p.observe_headers(BASE + "/b", {"Authorization": "changed"}, allow_rotation=True) == b
        assert p.data["access_bindings"][b]["revision"] == 2
        assert PRIVATE not in json.dumps(p.metadata())
    finally:
        p.close()
    assert stat.S_IMODE(p.path.stat().st_mode) == 0o600


def test_legacy_profile_and_binding_integrity(tmp_path):
    p = new_profile(tmp_path)
    try:
        p.data.pop("credential_policy")
        p.data["headers"] = {BASE: {"authorization": PRIVATE}}
        assert p.http_headers(BASE + "/old", CookieJar())["authorization"] == PRIVATE
        ref = p.observe_headers(BASE + "/a", {"Authorization": PRIVATE + "-a"})
        p.observe_headers(BASE + "/b", {"Authorization": PRIVATE + "-b"})
        assert p.http_headers(BASE + "/a", CookieJar())["authorization"] == PRIVATE + "-a"
        original = copy.deepcopy(p.data)
        p.data["access_bindings"][ref]["headers"]["authorization"] = "tampered"
        with pytest.raises(ValueError, match="integrity"):
            p.http_headers(BASE + "/a", CookieJar())
        p.data = original
        p.data["id"] = "different-profile"
        with pytest.raises(ValueError, match="unavailable"):
            p.http_headers(BASE + "/a", CookieJar(), access_binding=ref)
    finally:
        p.dirty = False
        p.close()


def test_graphql_context_keeps_filters_and_body_tokens():
    query = "query Rows($tenant:String!,$after:String,$first:Int!){items(tenant:$tenant,after:$after,first:$first){edges{node{id}} pageInfo{endCursor hasNextPage}}}"
    body = {"query": query, "variables": {"tenant": "a", "after": None, "first": 10}}
    original = request_context(BASE + "/graphql", "POST", body)
    changed = copy.deepcopy(body)
    changed["variables"]["after"] = "cursor2"
    assert request_context(BASE + "/graphql", "POST", changed) == original
    changed["variables"]["tenant"] = "b"
    assert request_context(BASE + "/graphql", "POST", changed) != original
    changed = {**body, "session_token": "body-bound"}
    assert request_context(BASE + "/graphql", "POST", changed) != original


def test_duplicate_query_filter_order_remains_part_of_credential_context():
    assert request_context(BASE + "/api?tenant=a&tenant=b&offset=0") != request_context(
        BASE + "/api?tenant=b&tenant=a&offset=0"
    )
    assert request_context(BASE + "/api?tenant=a&tenant=b&offset=0") == request_context(
        BASE + "/api?tenant=a&tenant=b&offset=100"
    )


async def test_native_generated_post_gate_runs_before_robots(tmp_path):
    from types import SimpleNamespace
    from magic_scraper.socrata import SocrataCollector

    p = new_profile(tmp_path, policy="legacy_origin")
    p.close()
    url = BASE + "/api/v3/views/abcd-1234/query.json"
    request = HarvestRequest(
        recipe={"url": url},
        access_profile="fixture",
        profiles_dir=str(tmp_path / "profiles"),
        allow_private=True,
        delay=0,
    )
    worker = SocrataCollector(request, tmp_path / "job")
    body = {"query": "SELECT * LIMIT 10"}
    key = worker.transport.profile.operation_key(url, "POST", body)
    worker.transport.access.observe(url, "authentication_required", operation=key)
    calls = []

    async def robots(_):
        calls.append("robots")
        return True

    worker.robots.robots_allowed = robots
    worker.store = SimpleNamespace(state={"failure_count": 0}, fail=lambda *a, **kw: None)
    try:
        assert await worker.fetch(url, body) is None
        assert calls == [] and worker.transport.requests == 0
    finally:
        await worker.transport.close()


def test_malformed_private_binding_registry_releases_profile_lease(tmp_path):
    p = new_profile(tmp_path)
    p.data["access_bindings"] = []
    p.close()
    for _ in range(2):
        with pytest.raises(ValueError, match="binding registry"):
            ProfileLease("fixture", tmp_path / "profiles")


def test_verified_operation_does_not_clear_other_failures_or_cooldowns():
    access = AccessController()
    access.observe(BASE + "/same", "authentication_required", operation="a")
    access.observe(BASE + "/same", "forbidden", operation="b")
    access.observe(BASE + "/same", "challenge")
    access.verify(BASE + "/same", "a")
    assert access.gate(BASE + "/same", "a") == ""
    assert access.gate(BASE + "/same", "b") == "forbidden"
    assert access.gate(BASE + "/same", "unknown") == "challenge"
    access.observe(BASE + "/same", "rate_limited", {"retry-after": "3600"})
    access.verify(BASE + "/same", "a")
    access.observe(BASE + "/public", "accessible")
    assert access.gate(BASE + "/same", "a") == "rate_limited"


async def test_bound_redirect_stops_before_forwarding_header(tmp_path):
    p = new_profile(tmp_path)
    ref = p.observe_headers(BASE + "/a", {"Authorization": PRIVATE})
    p.close()
    hits = []

    def response(req):
        hits.append(req.url.path)
        assert req.headers["Authorization"] == PRIVATE
        return httpx.Response(302, headers={"location": "/b"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        t = Transport(
            DiscoveryRequest(
                url=BASE,
                access_profile="fixture",
                profiles_dir=str(tmp_path / "profiles"),
                allow_private=True,
                respect_robots=False,
                delay=0,
            ),
            client=client,
        )
        try:
            with pytest.raises(ValueError, match="differs"):
                await t.request("GET", BASE + "/a", access_binding=ref)
        finally:
            await t.close()
    assert hits == ["/a"]


async def test_legacy_probe_pins_the_headers_that_actually_passed(tmp_path, monkeypatch):
    from magic_scraper.session_probe import verify_probes

    p = new_profile(tmp_path, policy="legacy_origin")
    p.data["headers"] = {BASE: {"authorization": PRIVATE}}
    original_client = httpx.AsyncClient

    def response(req):
        assert req.headers["Authorization"] == PRIVATE
        return httpx.Response(200, json={"items": [{"id": 1}]})

    monkeypatch.setattr(
        "magic_scraper.transport.httpx.AsyncClient",
        lambda **kw: original_client(transport=httpx.MockTransport(response), **kw),
    )
    request = PrepareSessionRequest(
        url=BASE,
        access_profile="fixture",
        profiles_dir=str(tmp_path / "profiles"),
        ready_selector="body",
        credential_policy="legacy_origin",
        allow_private=True,
        respect_robots=False,
        delay=0,
        probes=[{"url": BASE + "/unobserved", "row_path": "/items"}],
    )
    d = Discovery(request.model_copy(update={"access_profile": None, "profiles_dir": None}))
    try:
        result = await verify_probes(request, p, d, 0)
        ref = result["probes"][0]["access_binding"]
        assert (
            p.http_headers(BASE + "/unobserved", CookieJar(), access_binding=ref)["authorization"] == PRIVATE
        )
        assert p.metadata()["http_access_verified"]
    finally:
        await d.transport.close()
        p.close()


async def test_capture_binding_survives_compilation_and_page_normalization(tmp_path):
    p = new_profile(tmp_path)
    p.close()
    d = Discovery(
        DiscoveryRequest(
            url=BASE,
            access_profile="fixture",
            profiles_dir=str(tmp_path / "profiles"),
            requests_dir=str(tmp_path / "templates"),
        )
    )
    try:
        for tenant in ("a", "b"):
            ingest_exchange(
                d,
                BASE + "/query",
                "POST",
                200,
                json.dumps({"items": [{"id": tenant}], "total": 1}),
                request_body=json.dumps({"tenant": tenant, "offset": 10, "limit": 1}),
                request_headers={"Authorization": PRIVATE + tenant},
            )
        assert len(d.captures) == 2
        bindings = set()
        for capture in d.captures.values():
            recipe = compile_capture(
                CaptureCompileRequest(
                    capture=capture, requests_dir=str(tmp_path / "templates"), allow_read_post=True
                )
            )
            bindings.add(recipe.access_binding)
            normalized = canonical_collection(
                capture, tmp_path / "templates", tmp_path / "owned", allow_read_post=True
            )
            assert normalized.access_binding == recipe.access_binding
            assert PRIVATE not in json.dumps(capture.model_dump())
            assert PRIVATE not in recipe_identity(recipe)
        assert len(bindings) == 2 and all(len(x) == 64 for x in bindings)
        with pytest.raises(ValueError, match="exact capture"):
            compile_operation(
                next(iter(d.catalog.operations.values())),
                allow_read_post=True,
                requests_dir=str(tmp_path / "templates"),
            )
    finally:
        await d.transport.close()


@pytest.fixture
def scoped_site():
    state = {"epoch": 0, "hits": Counter(), "bad_probe": False, "expire_at": None, "bad_shape": False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send(self, code, body, kind="application/json", headers=None):
            raw = (body if isinstance(body, str) else json.dumps(body)).encode()
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            path = urlsplit(self.path).path
            state["hits"][path] += 1
            if path == "/prepare":
                state["epoch"] += 1
                epoch = state["epoch"]
                html = f"""<title>Read session</title><div id="ready" hidden>Ready</div><script>(async()=>{{
                for(const scope of ['a','b']) await fetch('/api/'+scope+'?offset=0&limit=100',{{headers:{{Authorization:'Bearer {PRIVATE}-'+scope+'-{epoch}'}}}});
                for(const tenant of ['a','b']) await fetch('/query',{{method:'POST',headers:{{'Content-Type':'application/json',Authorization:'Bearer {PRIVATE}-'+tenant+'-{epoch}'}},body:JSON.stringify({{tenant,offset:0,limit:100}})}});
                document.querySelector('#ready').hidden=false;}})()</script>"""
                return self.send(
                    200, html, "text/html", {"Set-Cookie": f"sid={epoch}; Path=/; HttpOnly; SameSite=Lax"}
                )
            if path.startswith("/api/"):
                scope = path.split("/")[-1]
                offset = int(parse_qs(urlsplit(self.path).query).get("offset", [0])[0])
                if state["expire_at"] is not None and offset == state["expire_at"]:
                    if not state.get("repeat_expiry"):
                        state["expire_at"] = None
                    state["epoch"] += 1
                expected = f"Bearer {PRIVATE}-{scope}-{state['epoch']}"
                if (
                    self.headers.get("Authorization") != expected
                    or f"sid={state['epoch']}" not in self.headers.get("Cookie", "")
                    or state["bad_probe"]
                ):
                    return self.send(401, {"error": "expired"})
                if state["bad_shape"]:
                    return self.send(200, {"items": [{"wrong": 1}], "tenant": scope})
                return self.send(
                    200,
                    {
                        "items": [{"id": i, "scope": scope} for i in range(offset, min(offset + 100, 1003))],
                        "total": 1003,
                        "tenant": scope,
                    },
                )
            return self.send(404, {"error": "missing"})

        def do_POST(self):
            state["hits"]["/query"] += 1
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            tenant, offset = body["tenant"], body["offset"]
            if self.headers.get("Authorization") != f"Bearer {PRIVATE}-{tenant}-{state['epoch']}":
                return self.send(401, {"error": "expired"})
            return self.send(
                200,
                {
                    "items": [{"id": i, "tenant": tenant} for i in range(offset, min(offset + 100, 203))],
                    "tenant": tenant,
                    "total": 203,
                },
            )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", state
    server.shutdown()
    server.server_close()
    thread.join()


def prepare_request(base, root, **kw):
    values = dict(
        url=base + "/prepare",
        access_profile="fixture",
        profiles_dir=str(root / "profiles"),
        ready_selector="#ready",
        browser="chromium",
        allow_private=True,
        respect_robots=False,
        delay=0,
        max_seconds=15,
        timeout=3,
        probes=[
            dict(
                url=base + "/api/a?offset=0&limit=100",
                row_path="/items",
                required_fields=["/id"],
                expected_values={"/tenant": "a"},
            )
        ],
    )
    values.update(kw)
    return PrepareSessionRequest(**values)


async def test_browser_probe_verifies_selected_operation_and_preserves_unrelated(scoped_site, tmp_path):
    base, state = scoped_site
    p = new_profile(tmp_path, base=base)
    p.data["access"] = {base: {"routes": {"/api/a": {"kind": "forbidden"}, "/api/b": {"kind": "forbidden"}}}}
    p.close()
    prepared = await prepare_session(prepare_request(base, tmp_path))
    assert prepared["http_access_verified"] and prepared["verified_probe_count"] == 1
    assert prepared["readiness"] == "http_probes_verified" and PRIVATE not in json.dumps(prepared)
    p = ProfileLease("fixture", tmp_path / "profiles")
    try:
        controller = AccessController(p.data["access"])
        a = base + "/api/a?offset=0&limit=100"
        b = base + "/api/b?offset=0&limit=100"
        assert controller.gate(a, p.operation_key(a)) == ""
        assert controller.gate(b, p.operation_key(b)) == "forbidden"
        p.observe_headers(a, {"Authorization": "rotated"}, allow_rotation=True)
        assert not p.metadata()["http_access_verified"]
        p.dirty = False
    finally:
        p.close()
    assert prepared["requests"] == sum(state["hits"].values())


@pytest.mark.parametrize("failure", ["bad_probe", "bad_shape"])
async def test_ready_page_cannot_promote_failed_api_probe(scoped_site, tmp_path, failure):
    base, state = scoped_site
    await prepare_session(prepare_request(base, tmp_path))
    path = tmp_path / "profiles/fixture.json"
    before = path.read_bytes()
    state[failure] = True
    with pytest.raises(ValueError, match="probe") as exc:
        await prepare_session(prepare_request(base, tmp_path))
    assert exc.value.session_metrics["requests"] >= 4
    assert path.read_bytes() == before


async def test_cancelled_probe_preserves_profile(scoped_site, tmp_path, monkeypatch):
    base, _ = scoped_site
    await prepare_session(prepare_request(base, tmp_path))
    path = tmp_path / "profiles/fixture.json"
    before = path.read_bytes()

    async def cancelled(*a, **kw):
        raise asyncio.CancelledError()

    monkeypatch.setattr("magic_scraper.session_probe.verify_probes", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await prepare_session(prepare_request(base, tmp_path))
    assert path.read_bytes() == before


async def test_automatic_expiry_repair_resumes_exact_dataset(scoped_site, tmp_path):
    base, state = scoped_site
    preparation = prepare_request(base, tmp_path)
    prepared = await prepare_session(preparation)
    binding = prepared["probes"][0]["access_binding"]
    request = HarvestRequest(
        recipe=CollectionRecipe(
            url=base + "/api/a?offset=0&limit=100",
            row_path="/items",
            key_paths=["/id"],
            access_binding=binding,
        ),
        access_profile="fixture",
        profiles_dir=str(tmp_path / "profiles"),
        allow_private=True,
        respect_robots=False,
        delay=0,
        max_seconds=45,
        session_repair=preparation,
    )
    before = sum(state["hits"].values())
    state["expire_at"] = 200
    result = await harvest(request, tmp_path / "job")
    assert result["status"] == "complete", result
    assert result["records"] == 1003 and result["duplicates"] == 0
    assert result["resume_anchor_checks"] >= 1
    assert len(result["session_repairs"]) == 1 and result["session_repairs"][0]["status"] == "verified"
    assert result["metrics"]["requests"] == sum(state["hits"].values()) - before
    path = tmp_path / "job/records.jsonl"
    assert [json.loads(line)["id"] for line in path.read_text().splitlines()] == list(range(1003))
    dataset = path.read_bytes()
    history = (tmp_path / "job/session-repair.json").read_bytes()
    repeated = await harvest(request, tmp_path / "job")
    assert repeated["metrics"]["requests"] == 0 and path.read_bytes() == dataset
    assert (tmp_path / "job/session-repair.json").read_bytes() == history
    for path in (tmp_path / "job").glob("*.json"):
        assert PRIVATE not in path.read_text()


async def test_repair_request_budget_stops_without_extra_browser(scoped_site, tmp_path):
    base, state = scoped_site
    prep = prepare_request(base, tmp_path)
    await prepare_session(prep)
    before = state["hits"]["/prepare"]
    state["epoch"] += 1
    result = await harvest(
        HarvestRequest(
            recipe={"url": base + "/api/a?offset=0&limit=100", "row_path": "/items"},
            access_profile="fixture",
            profiles_dir=str(tmp_path / "profiles"),
            allow_private=True,
            respect_robots=False,
            delay=0,
            max_requests=1,
            session_repair=prep,
        ),
        tmp_path / "job",
    )
    assert result["status"] == "partial" and result["metrics"]["requests"] == 1
    assert state["hits"]["/prepare"] == before


def test_probe_rejects_post_without_template_and_write_routes():
    with pytest.raises(ValueError):
        SessionProbe(url=BASE + "/query", method="POST")
    with pytest.raises(ValueError):
        SessionProbe(url=BASE + "/delete/account")


@pytest.mark.parametrize("adapter", ["tableau"])
async def test_native_collector_cannot_ignore_pinned_operation_binding(tmp_path, adapter):
    with pytest.raises(ValueError, match="Tableau source differs"):
        await harvest(
            HarvestRequest(
                recipe={"url": BASE + "/views/Fixture/View", "adapter": adapter, "access_binding": "f" * 64}
            ),
            tmp_path / "job",
        )
    assert not (tmp_path / "job").exists()


async def test_scoped_post_probes_and_collection_select_each_body(scoped_site, tmp_path):
    from magic_scraper.request_templates import save_request

    base, _ = scoped_site
    templates = tmp_path / "templates"
    refs = {
        tenant: save_request(
            base + "/query", "POST", {"tenant": tenant, "offset": 0, "limit": 100}, templates
        )
        for tenant in ("a", "b")
    }
    prep = prepare_request(
        base,
        tmp_path,
        requests_dir=str(templates),
        probes=[
            dict(
                url=base + "/query",
                method="POST",
                request_ref=ref,
                allow_read_post=True,
                row_path="/items",
                required_fields=["/id"],
                expected_values={"/tenant": tenant},
            )
            for tenant, ref in refs.items()
        ],
    )
    prepared = await prepare_session(prep)
    assert prepared["http_access_verified"] and prepared["verified_probe_count"] == 2
    for (tenant, ref), probe in zip(refs.items(), prepared["probes"]):
        recipe = CollectionRecipe(
            url=base + "/query",
            method="POST",
            read_only=True,
            request_ref=ref,
            access_binding=probe["access_binding"],
            row_path="/items",
            key_paths=["/id"],
        )
        result = await harvest(
            HarvestRequest(
                recipe=recipe,
                requests_dir=str(templates),
                access_profile="fixture",
                profiles_dir=str(tmp_path / "profiles"),
                allow_private=True,
                respect_robots=False,
                delay=0,
            ),
            tmp_path / tenant,
        )
        assert result["status"] == "complete" and result["records"] == 203
        records = [
            json.loads(line) for line in (tmp_path / tenant / "records.jsonl").read_text().splitlines()
        ]
        assert {r["tenant"] for r in records} == {tenant}


async def test_cooldown_prevents_browser_repair_without_mutation(scoped_site, tmp_path):
    base, state = scoped_site
    p = new_profile(tmp_path, base=base)
    p.data["access"] = {base: {"kind": "rate_limited", "retry_at": time.time() + 3600}}
    p.close()
    before = p.path.read_bytes()
    with pytest.raises(ValueError, match="cooldown"):
        await prepare_session(prepare_request(base, tmp_path))
    assert p.path.read_bytes() == before and not state["hits"]


async def test_selector_only_scoped_preparation_keeps_access_failures(scoped_site, tmp_path):
    base, _ = scoped_site
    p = new_profile(tmp_path, base=base)
    blocked = {base: {"routes": {"/api/a": {"kind": "forbidden"}}}}
    p.data["access"] = blocked
    p.close()
    result = await prepare_session(prepare_request(base, tmp_path, probes=[]))
    assert not result["http_access_verified"] and result["access"] == blocked


async def test_expired_profile_can_be_repaired_before_first_checkpoint(scoped_site, tmp_path):
    base, _ = scoped_site
    prep = prepare_request(base, tmp_path)
    await prepare_session(prep)
    p = ProfileLease("fixture", tmp_path / "profiles")
    p.data["expires_at"] = time.time() - 1
    p.dirty = True
    p.close()
    result = await harvest(
        HarvestRequest(
            recipe={"url": base + "/api/a?offset=0&limit=100", "row_path": "/items"},
            access_profile="fixture",
            profiles_dir=str(tmp_path / "profiles"),
            allow_private=True,
            respect_robots=False,
            delay=0,
            max_seconds=30,
            session_repair=prep,
        ),
        tmp_path / "job",
    )
    assert result["status"] == "complete" and len(result["session_repairs"]) == 1


async def test_repeated_expiry_stops_at_declared_repair_limit(scoped_site, tmp_path):
    base, state = scoped_site
    prep = prepare_request(base, tmp_path)
    await prepare_session(prep)
    state.update(expire_at=200, repeat_expiry=True)
    result = await harvest(
        HarvestRequest(
            recipe={"url": base + "/api/a?offset=0&limit=100", "row_path": "/items"},
            access_profile="fixture",
            profiles_dir=str(tmp_path / "profiles"),
            allow_private=True,
            respect_robots=False,
            delay=0,
            max_seconds=30,
            session_repair=prep,
            max_session_repairs=1,
        ),
        tmp_path / "job",
    )
    assert result["status"] == "partial" and result["records"] == 200
    assert len(result["session_repairs"]) == 1 and state["hits"]["/prepare"] == 2


async def test_failed_automatic_repair_counts_requests_and_preserves_checkpoint(scoped_site, tmp_path):
    base, state = scoped_site
    prep = prepare_request(base, tmp_path)
    await prepare_session(prep)
    state["bad_probe"] = True
    before = sum(state["hits"].values())
    result = await harvest(
        HarvestRequest(
            recipe={"url": base + "/api/a?offset=0&limit=100", "row_path": "/items"},
            access_profile="fixture",
            profiles_dir=str(tmp_path / "profiles"),
            allow_private=True,
            respect_robots=False,
            delay=0,
            max_seconds=30,
            session_repair=prep,
        ),
        tmp_path / "job",
    )
    assert result["status"] == "partial" and result["records"] == 0
    assert result["session_repairs"][0]["status"] == "failed"
    assert result["metrics"]["requests"] == sum(state["hits"].values()) - before
