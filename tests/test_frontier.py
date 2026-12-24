"""Observable resource recovery, cross-source discovery and durable queue behavior."""

import asyncio
import json
import sqlite3
import sys
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from filelock import FileLock

from magic_scraper.frontier import crawl_resources
from magic_scraper.frontier_spec import FrontierRequest
from magic_scraper.harvest import HarvestRequest, harvest
from magic_scraper.models import ApiOperation
from magic_scraper.recipes import compile_operation
from magic_scraper.sessions import ProfileLease

BASE = "https://publisher.test"


def request(**kw):
    return FrontierRequest(
        **{
            "url": BASE + "/",
            "respect_robots": False,
            "allow_private": True,
            "delay": 0,
            "conventional_documents": False,
            "recover_links": False,
            **kw,
        }
    )


def html(body, code=200):
    return httpx.Response(code, text=body, headers={"content-type": "text/html"})


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


async def finish(req, out, client, runs=30):
    for _ in range(runs):
        result = await crawl_resources(req, out, client=client)
        if not result["states"].get("pending"):
            return result
    pytest.fail("Resource frontier did not drain")


async def test_cross_source_resume_preserves_associations_and_collects_api(tmp_path):
    pdf, related = tmp_path / "links.jsonl", tmp_path / "relations.jsonl"
    pdf.write_text(
        json.dumps({"file": "pdf-a", "page": 3, "index": 0, "link": {"uri": BASE + "/shared"}}) + "\n"
    )
    related.write_text(
        json.dumps({"_relation": {"object_id": 700}, "record": {"attributes": {"site": BASE + "/shared"}}})
        + "\n"
    )
    hits = Counter()

    def handler(r):
        hits[str(r.url)] += 1
        if r.url.path == "/":
            return html(
                '<a href="/shared">Shared</a><a href="/file.csv">Download</a><script>fetch("/api/items?page=1")</script>'
            )
        if r.url.path == "/shared":
            return html('<a href="/">Home</a>')
        page = int(r.url.params.get("page", 1))
        return httpx.Response(
            200,
            json={
                "items": [{"id": i} for i in range((page - 1) * 3, min(page * 3, 8))],
                "has_next": page < 3,
            },
        )

    req = request(
        imports=[{"path": str(pdf), "kind": "pdf_links"}, {"path": str(related), "kind": "related_records"}],
        max_resources_per_run=1,
    )
    out = tmp_path / "crawl"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first = await crawl_resources(req, out, client=client)
        assert first["states"]["pending"] and first["resources_this_run"] == 1
        result = await finish(req, out, client)
        assert result["states"] == {"done": 3, "download": 1}
        assert result["frontier_exhausted"] and not result["whole_site_complete"]
        shared = [a for a in rows(out / "associations.jsonl") if a["item"]["url"] == BASE + "/shared"]
        assert len(shared) == 3
        assert any(a["item"]["provenance"].get("page") == 3 for a in shared)
        assert any(
            a["item"]["provenance"].get("relation", {}).get("object_id") == 700
            for a in shared
            if isinstance(a["item"]["provenance"].get("relation"), dict)
        )
        assert hits[BASE + "/shared"] == 1 and hits[BASE + "/"] == 1
        pure = {
            p: p.read_bytes()
            for p in out.iterdir()
            if p.suffix in {".jsonl", ".html"} or p.name in {"site-graph.json", "api-catalog.json"}
        }
        again = await crawl_resources(req, out, client=client)
        assert again["metrics"]["requests"] == 0
        assert all(p.read_bytes() == raw for p, raw in pure.items())
        op = next(x for x in json.loads((out / "api-catalog.json").read_text()) if "/api/items" in x["url"])
        recipe = compile_operation(ApiOperation.model_validate(op))
        collected = await harvest(
            HarvestRequest(recipe=recipe, respect_robots=False, allow_private=True, delay=0),
            tmp_path / "records",
            client=client,
        )
        assert collected["records"] == 8
        assert rows(tmp_path / "records/records.jsonl") == [{"id": i} for i in range(8)]
    assert rows(out / "downloads.private.jsonl")[0]["url"] == BASE + "/file.csv"


async def test_document_context_and_depth_growth(tmp_path):
    hits = Counter()

    def handler(r):
        hits[r.url.path] += 1
        if r.url.path == "/":
            return html('<a href="/one/page">One</a><a href="/two/page">Two</a>')
        if r.url.path.endswith("page"):
            return html('<script src="/assets/shared.js"></script>')
        if r.url.path.endswith(".js"):
            return httpx.Response(
                200, text='fetch("./api/data")', headers={"content-type": "application/javascript"}
            )
        return httpx.Response(200, json={"items": [{"id": r.url.path}]})

    req = request(max_depth=0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first = await crawl_resources(req, tmp_path, client=client)
        assert first["states"]["depth_boundary"] == 2
        final = await finish(req.model_copy(update={"max_depth": 4}), tmp_path, client)
    assert final["frontier_exhausted"]
    assert hits["/"] == 1 and hits["/assets/shared.js"] == 2
    assert hits["/one/api/data"] == hits["/two/api/data"] == 1


@pytest.mark.parametrize(
    "limit,value", [("max_resources", 1), ("max_record_bytes", 1024), ("max_checkpoint_bytes", 5000)]
)
async def test_atomic_capacity_stop_can_resume(tmp_path, limit, value):
    def handler(r):
        return (
            html("<title>Root</title>" + "".join(f'<a href="/p{i}">Page {i}</a>' for i in range(5)))
            if r.url.path == "/"
            else html("done")
        )

    req = request(**{limit: value})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        stopped = await crawl_resources(req, tmp_path, client=client)
        assert stopped["states"] == {"pending": 1}
        assert stopped["reason"] in {"resource_limit", "checkpoint_record_limit", "checkpoint_byte_limit"}
        final = await finish(request(), tmp_path, client)
        assert final["states"] == {"done": 6}


async def test_request_budget_does_not_commit_robots_failure(tmp_path):
    def handler(r):
        return (
            httpx.Response(200, text="User-agent: *\nDisallow:\n", headers={"content-type": "text/plain"})
            if r.url.path == "/robots.txt"
            else html("done")
        )

    req = request(respect_robots=True, max_requests=1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first = await crawl_resources(req, tmp_path, client=client)
        assert first["states"] == {"pending": 1}
        final = await crawl_resources(req.model_copy(update={"max_requests": 5}), tmp_path, client=client)
        assert final["states"] == {"done": 1}


async def test_deadline_and_cancellation_leave_pending_work(tmp_path):
    async def slow(r):
        await asyncio.sleep(1)
        return html("done")

    async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as client:
        first = await crawl_resources(request(max_seconds=0.03), tmp_path, client=client)
        assert first["reason"] == "run_time_budget" and first["states"] == {"pending": 1}
        work = asyncio.create_task(crawl_resources(request(), tmp_path, client=client))
        await asyncio.sleep(0.02)
        work.cancel()
        with pytest.raises(asyncio.CancelledError):
            await work
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: html("done"))) as client:
        final = await crawl_resources(request(), tmp_path, client=client)
        assert final["states"] == {"done": 1}


@pytest.mark.parametrize("mutation", ["body", "index", "inventory"])
async def test_checkpoint_corruption_stops_before_network(tmp_path, mutation):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: html("done"))) as client:
        await crawl_resources(request(), tmp_path, client=client)
    with sqlite3.connect(tmp_path / "frontier.sqlite3") as db:
        if mutation == "body":
            db.execute("UPDATE entries SET body='{}' WHERE kind='task'")
        elif mutation == "index":
            db.execute("UPDATE entries SET status='pending' WHERE kind='task'")
        else:
            db.execute("DELETE FROM entries WHERE kind='association'")

    def forbidden(r):
        raise AssertionError("Corrupt checkpoint issued a request")

    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as client:
        with pytest.raises(ValueError, match="integrity|disagrees"):
            await crawl_resources(request(), tmp_path, client=client)


async def test_imports_are_immutable_appendable_and_atomic(tmp_path):
    path, extra = tmp_path / "seed.jsonl", tmp_path / "extra.jsonl"
    path.write_text(json.dumps({"url": BASE + "/one"}) + "\n")
    extra.write_text(json.dumps({"url": BASE + "/two"}) + "\n")
    req = request(imports=[{"path": str(path), "kind": "resources"}])
    out = tmp_path / "queue"
    hits = Counter()

    def handler(r):
        hits[r.url.path] += 1
        return html("done")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await crawl_resources(req, out, client=client)
        req = FrontierRequest.model_validate(
            {
                **req.model_dump(),
                "imports": [*req.model_dump()["imports"], {"path": str(extra), "kind": "resources"}],
            }
        )
        final = await crawl_resources(req, out, client=client)
        assert final["states"] == {"done": 3} and hits["/"] == 1
        path.write_text(json.dumps({"url": BASE + "/replacement"}) + "\n")
        with pytest.raises(ValueError, match="contents changed"):
            await crawl_resources(req, out, client=client)
        assert hits["/replacement"] == 0


async def test_rate_limit_deadline_survives_restart_and_explicit_retry(tmp_path, monkeypatch):
    now = [2000000000.0]
    monkeypatch.setattr("time.time", lambda: now[0])
    hits = 0

    def handler(r):
        nonlocal hits
        hits += 1
        return httpx.Response(429, headers={"Retry-After": "300"}) if hits == 1 else html("done")

    req = request(timeout=0.1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first = await crawl_resources(req, tmp_path, client=client)
        assert first["states"] == {"retry": 1}
        again = await crawl_resources(req.model_copy(update={"retry_failed": True}), tmp_path, client=client)
        assert again["metrics"]["requests"] == 0 and hits == 1
        now[0] += 301
        final = await crawl_resources(req, tmp_path, client=client)
        assert final["states"] == {"done": 1} and hits == 2


async def test_access_repair_and_scope_contract(tmp_path):
    denied = [True]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: html("denied", 403) if denied[0] else html("done"))
    ) as client:
        first = await crawl_resources(request(), tmp_path, client=client)
        assert first["states"] == {"blocked": 1}
        denied[0] = False
        again = await crawl_resources(request(), tmp_path, client=client)
        assert again["metrics"]["requests"] == 0
        final = await crawl_resources(request(retry_failed=True), tmp_path, client=client)
        assert final["states"] == {"done": 1}
        with pytest.raises(ValueError, match="scope/capture/profile"):
            await crawl_resources(request(allowed_hosts=["another.test"]), tmp_path, client=client)


async def test_private_replay_and_download_manifest(tmp_path):
    marker = "private-fixture-token"
    seen = []

    def handler(r):
        seen.append(str(r.url))
        if r.url.path == "/":
            return html(f'<a href="/data?token={marker}">Data</a>')
        return httpx.Response(200, content=b"%PDF-payload", headers={"content-type": "application/pdf"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await crawl_resources(request(), tmp_path, client=client)
    assert result["states"] == {"done": 1, "download": 1}
    assert any(marker in url for url in seen)
    assert marker in (tmp_path / "downloads.private.jsonl").read_text()
    assert (tmp_path / "frontier.sqlite3").stat().st_mode & 0o777 == 0o600
    for path in tmp_path.iterdir():
        if path.suffix in {".jsonl", ".json", ".html"} and path.name != "downloads.private.jsonl":
            assert marker not in path.read_text(), path


async def test_output_lock_and_legacy_directory(tmp_path):
    with FileLock(tmp_path / "frontier.lock"):
        with pytest.raises(ValueError, match="locked"):
            await crawl_resources(request(), tmp_path)
    (tmp_path / "unknown.txt").write_text("preserve")
    with pytest.raises(ValueError, match="empty output"):
        await crawl_resources(request(), tmp_path)


@pytest.mark.parametrize("ambiguous,fields", [(False, []), (True, []), (False, ["missing"])])
async def test_observed_replacement_requires_unique_identity_and_fields(tmp_path, ambiguous, fields):
    def handler(r):
        if r.url.path == "/":
            return html(
                '<a href="/old">Annual Population</a><a href="/new">Report</a>'
                + ('<a href="/other">Alternative</a>' if ambiguous else "")
            )
        if r.url.path == "/old":
            return html("gone", 404)
        return html("<title>Annual Population</title><table><tr><td>population</td><td>100</td></tr></table>")

    req = request(
        recover_links=True,
        resources=[{"url": BASE + "/old", "title": "Annual Population", "required_fields": fields}],
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await crawl_resources(req, tmp_path, client=client)
    recovery = rows(tmp_path / "recoveries.jsonl")[0]
    if ambiguous or fields:
        assert recovery["state"] == "unresolved" and result["states"]["failed"] == 1
    else:
        assert recovery["selected_url"] == BASE + "/new" and result["states"]["recovered"] == 1


async def test_profile_identity_cookie_rotation_and_denied_binary(tmp_path):
    profiles = tmp_path / "profiles"
    lease = ProfileLease("frontier", profiles, create=True)
    lease.data = {
        "schema_version": 1,
        "id": "frontier-user",
        "revision": 0,
        "origins": [BASE],
        "expires_at": time.time() + 3600,
        "storage": {"cookies": [], "origins": []},
        "headers": {},
    }
    lease.dirty = True
    lease.close()
    req = request(access_profile="frontier", profiles_dir=str(profiles), max_resources_per_run=1)

    def handler(r):
        if r.url.path == "/":
            return httpx.Response(
                200,
                text='<a href="/protected">Protected</a>',
                headers={"content-type": "text/html", "Set-Cookie": "proof=rotated; Path=/; Secure"},
            )
        assert "proof=rotated" in r.headers.get("cookie", "")
        return httpx.Response(
            200,
            content=b"challenge",
            headers={"content-type": "application/octet-stream", "cf-mitigated": "challenge"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await crawl_resources(req, tmp_path / "crawl", client=client)
        final = await crawl_resources(req, tmp_path / "crawl", client=client)
        assert final["states"] == {"done": 1, "blocked": 1}
        assert not rows(tmp_path / "crawl/downloads.private.jsonl")
        lease = ProfileLease("frontier", profiles)
        lease.data["id"] = "different-user"
        lease.dirty = True
        lease.close()
        with pytest.raises(ValueError, match="identity changed"):
            await crawl_resources(req, tmp_path / "crawl", client=client)


async def test_killed_cli_keeps_committed_children_and_replays_inflight(tmp_path):
    hits = Counter()
    waiting, release = threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            hits[self.path] += 1
            if self.path == "/slow" and hits[self.path] == 1:
                waiting.set()
                release.wait(10)
            body = b'<a href="/slow">Next</a>' if self.path == "/" else b"<html>done</html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    req = request(url=base + "/")
    spec = tmp_path / "spec.json"
    spec.write_text(req.model_dump_json())
    out = tmp_path / "crawl"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "magic_scraper",
        "crawl-resources",
        "--spec",
        str(spec),
        "--out",
        str(out),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert await asyncio.to_thread(waiting.wait, 10)
        process.kill()
        await process.communicate()
        assert process.returncode != 0
        release.set()
        final = await crawl_resources(req, out)
        assert final["frontier_exhausted"] and final["states"] == {"done": 2}
        assert hits["/"] == 1 and hits["/slow"] == 2
    finally:
        release.set()
        if process.returncode is None:
            process.kill()
            await process.communicate()
        await asyncio.to_thread(server.shutdown)
        server.server_close()
        thread.join()


async def test_retry_ceiling_and_malformed_import_rollback(tmp_path, monkeypatch):
    clock = [2000000000.0]
    monkeypatch.setattr("time.time", lambda: clock[0])
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503))) as client:
        req = request(max_attempts=2)
        first = await crawl_resources(req, tmp_path / "crawl", client=client)
        assert first["states"] == {"retry": 1}
        clock[0] += 20
        second = await crawl_resources(req, tmp_path / "crawl", client=client)
        assert second["states"] == {"failed": 1}
        final = await crawl_resources(req, tmp_path / "crawl", client=client)
        assert final["metrics"]["requests"] == 0
    source = tmp_path / "bad.jsonl"
    source.write_text(json.dumps({"url": BASE + "/valid"}) + '\n{"url":')
    req = request(imports=[{"path": str(source), "kind": "resources"}])
    with pytest.raises(ValueError, match="Malformed"):
        await crawl_resources(req, tmp_path / "bad")
    with sqlite3.connect(tmp_path / "bad/frontier.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM entries").fetchone()[0] == 0


async def test_cross_host_recovery_uses_observed_publisher_chain(tmp_path):
    old, new = "https://old.test/views/Population/Annual", "https://new.test/views/Population/Annual"

    def handler(r):
        if r.url.host == "publisher.test":
            return html(f'<a href="{old}">Old report</a><iframe src="{new}"></iframe>')
        if r.url.host == "old.test":
            return html("gone", 404)
        return html("<table><tr><td>population</td><td>105</td></tr></table>")

    req = request(
        allowed_hosts=["old.test", "new.test"],
        recover_links=True,
        resources=[{"url": old, "required_fields": ["population"]}],
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await crawl_resources(req, tmp_path, client=client)
        assert result["states"]["recovered"] == 1
        rec = rows(tmp_path / "recoveries.jsonl")[0]
        assert rec["selected_url"] == new
        assert rec["candidates"][0]["shared_publisher_seeds"]
        graph = json.loads((tmp_path / "site-graph.json").read_text())
        assert any(e["relation"] == "has_recovery_decision" for e in graph["edges"])
        before = (tmp_path / "site-graph.json").read_bytes()
        again = await crawl_resources(req, tmp_path, client=client)
        assert again["metrics"]["requests"] == 0
        assert (tmp_path / "site-graph.json").read_bytes() == before


async def test_new_evidence_can_make_prior_recovery_ambiguous(tmp_path):
    def handler(r):
        if r.url.path == "/":
            return html('<a href="/old">Annual Population</a><a href="/new">Report</a>')
        if r.url.path == "/old":
            return html("gone", 404)
        return html("<title>Annual Population</title>")

    req = request(recover_links=True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first = await crawl_resources(req, tmp_path, client=client)
        assert first["states"]["recovered"] == 1
        req = FrontierRequest.model_validate({**req.model_dump(), "resources": [{"url": BASE + "/second"}]})
        second = await crawl_resources(req, tmp_path, client=client)
        assert second["states"]["failed"] == 1 and not second["states"].get("recovered")
        recovery = rows(tmp_path / "recoveries.jsonl")[0]
        assert recovery["reason"] == "ambiguous_observed_replacements"


async def test_private_document_context_resumes_scripts(tmp_path):
    private = BASE + "/directory/page?token=fixture-private"
    hits = Counter()

    def handler(r):
        hits[r.url.path] += 1
        if r.url.path.endswith("page"):
            return html('<script src="/asset.js"></script>')
        if r.url.path == "/asset.js":
            return httpx.Response(
                200, text='fetch("./records")', headers={"content-type": "application/javascript"}
            )
        return httpx.Response(200, json={"items": [{"id": 1}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        final = await finish(request(url=private, max_resources_per_run=1), tmp_path, client)
        assert final["frontier_exhausted"] and hits["/directory/records"] == 1
        assert "fixture-private" not in (tmp_path / "resources.jsonl").read_text()
        assert "fixture-private" not in (tmp_path / "site-graph.json").read_text()


async def test_saved_discovery_import_preserves_evidence_and_excludes_post(tmp_path):
    from magic_scraper.discovery import Discovery
    from magic_scraper.models import DiscoveryRequest
    from magic_scraper.transport import Transport

    hits = Counter()

    def handler(r):
        hits[r.url.path] += 1
        if r.url.path == "/":
            return html('<script>fetch("/data"); fetch("/write", {method:"POST"})</script>')
        return httpx.Response(200, json={"items": [{"id": 5}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        policy = DiscoveryRequest(url=BASE + "/", respect_robots=False, allow_private=True, delay=0)
        transport = Transport(policy, client=client)
        d = Discovery(policy, transport=transport)
        await d.run()
        await transport.close()
        report = tmp_path / "saved-report.json"
        report.write_text(json.dumps(d.report()))
        hits.clear()
        req = request(imports=[{"path": str(report), "kind": "discovery"}])
        out = tmp_path / "crawl"
        result = await crawl_resources(req, out, client=client)
        assert result["frontier_exhausted"] and hits["/data"]
        assert hits["/write"] == 0
        assocs = rows(out / "associations.jsonl")
        assert any(
            a["source"].get("kind") == "discovery" and a["item"]["provenance"].get("evidence_ids")
            for a in assocs
        )


async def test_recovery_uses_collected_api_behind_embedded_page(tmp_path):
    def handler(r):
        if r.url.path == "/":
            return html('<a href="/old">Annual Population</a><a href="/new">Report</a>')
        if r.url.path == "/old":
            return html("gone", 404)
        if r.url.path == "/new":
            return html('<title>Annual Population</title><iframe src="/embedded"></iframe>')
        if r.url.path == "/embedded":
            return html('<script>fetch("/api/actual")</script>')
        return httpx.Response(200, json={"records": [{"population": 100}]})

    req = request(
        recover_links=True,
        max_resources_per_run=1,
        resources=[{"url": BASE + "/old", "title": "Annual Population", "required_fields": ["population"]}],
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        final = await finish(req, tmp_path, client)
        assert final["states"]["recovered"] == 1
        recovery = rows(tmp_path / "recoveries.jsonl")[0]
        assert recovery["selected_url"] == BASE + "/new"
        assert "population" in recovery["candidates"][0]["populated_fields"]
