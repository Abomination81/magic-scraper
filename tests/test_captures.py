"""Concrete request identity, durable capture imports and real browser acquisition."""

import asyncio
import json
import shutil
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from magic_scraper.acquisition import Acquisition, acquire_site
from magic_scraper.acquisition_spec import AcquisitionRequest
from magic_scraper.artifacts import write_bundle
from magic_scraper.browser import ingest_exchange
from magic_scraper.captures import CaptureCompileRequest, compile_capture
from magic_scraper.discovery import Discovery
from magic_scraper.models import DiscoveryRequest
from magic_scraper.recipes import compile_operation
from magic_scraper.request_templates import load_request

BASE = "https://capture.test"
QUERY = "query Catalog($region:String!, $first:Int!, $after:String) { items(region:$region,first:$first,after:$after) { edges { node { id region } } pageInfo { endCursor hasNextPage } totalCount } }"


def body(region="north", after=None):
    return {"query": QUERY, "variables": {"region": region, "first": 2, "after": after}}


def data(payload, total=5):
    variables = payload["variables"]
    start = int(variables.get("after") or 0)
    end = min(start + variables["first"], total)
    region = variables["region"]
    return {
        "data": {
            "items": {
                "edges": [{"node": {"id": f"{region}-{i}", "region": region}} for i in range(start, end)],
                "pageInfo": {"endCursor": str(end), "hasNextPage": end < total},
                "totalCount": total,
            }
        }
    }


async def capture_inputs(path, payloads=None, endpoint="/graphql", responses=None, limit=100):
    templates = path / "templates"
    d = Discovery(DiscoveryRequest(url=BASE, requests_dir=str(templates), max_operations=limit))
    try:
        for i, payload in enumerate(payloads or [body(), body("south"), body(after="2")]):
            ingest_exchange(
                d,
                BASE + endpoint,
                "POST",
                200,
                json.dumps(responses[i] if responses else data(payload)),
                request_body=json.dumps(payload),
                action=f"select:{i}",
            )
        report = d.report()
        write_bundle(report, path / "capture")
        return d, path / "capture/api-captures.jsonl", templates
    finally:
        await d.transport.close()


def request(path, templates, **kw):
    return AcquisitionRequest(
        discovery={
            "url": BASE,
            "conventional_documents": False,
            "respect_robots": False,
            "allow_private": True,
            "delay": 0,
            "max_depth": 0,
        },
        capture_imports=[{"path": str(path), "requests_dir": str(templates)}],
        harvest={"delay": 0},
        follow_record_links=False,
        **kw,
    )


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def handler(hits):
    def respond(r):
        hits[r.method, str(r.url)] += 1
        if r.method == "POST":
            return httpx.Response(200, json=data(json.loads(r.content)))
        return httpx.Response(200, text="<title>Fixture</title>", headers={"content-type": "text/html"})

    return respond


async def test_capture_variants_compile_exact_inputs_and_aggregate_is_ambiguous(tmp_path):
    d, path, templates = await capture_inputs(tmp_path)
    assert len(d.catalog.operations) == 1 and len(d.captures) == 3
    with pytest.raises(ValueError, match="exact capture"):
        compile_operation(next(iter(d.catalog.operations.values())), requests_dir=templates)
    observed = []
    for raw in rows(path):
        recipe = compile_capture(CaptureCompileRequest(capture=raw, requests_dir=str(templates)))
        observed.append(load_request(recipe.request_ref, templates)["body"]["variables"])
    assert {v["region"] for v in observed} == {"north", "south"}
    assert {v["after"] for v in observed} == {None, "2"}


async def test_import_collects_both_filters_deduplicates_pages_and_reuses_without_sources(tmp_path):
    _, path, templates = await capture_inputs(tmp_path)
    req, hits, out = request(path, templates, max_stages_per_run=1), Counter(), tmp_path / "out"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler(hits))) as client:
        for i in range(10):
            result = await acquire_site(req, out, client=client)
            if result["pipeline_exhausted"]:
                break
        assert result["pipeline_exhausted"]
        jobs = [j for j in rows(out / "jobs.jsonl") if j["kind"] == "api"]
        assert len(jobs) == 2
        actual = [r for j in jobs for r in rows(Path(j["artifacts"]["dataset"]["path"]))]
        assert {r["id"] for r in actual} == {
            f"{region}-{i}" for region in ("north", "south") for i in range(5)
        }
        assert len([a for a in rows(out / "associations.jsonl") if "capture" in a["source"]]) == 3
        assert sum(n for (method, _), n in hits.items() if method == "POST") == 6
        before = {p.name: p.read_bytes() for p in out.glob("*.jsonl")}
        path.unlink()
        shutil.rmtree(templates)
        assert not templates.exists()
        result = await acquire_site(req, out, client=client)
    assert result["requests_this_run"] == result["stages_this_run"] == 0
    assert all((out / p).read_bytes() == raw for p, raw in before.items())


@pytest.mark.parametrize(
    "mutation", ["capture_hash", "template_hash", "template_missing", "scope", "profile", "template_url_type"]
)
async def test_untrusted_import_stops_before_network(tmp_path, mutation):
    _, path, templates = await capture_inputs(tmp_path, [body()])
    raw = rows(path)[0]
    template = templates / (raw["request_ref"] + ".json")
    if mutation == "capture_hash":
        raw["action"] = "changed"
    elif mutation == "template_hash":
        template.write_text("{}")
    elif mutation == "template_missing":
        template.unlink()
    elif mutation == "template_url_type":
        from magic_scraper.batch_spec import digest
        from magic_scraper.recipes import canonical
        from magic_scraper.request_templates import encode
        import hashlib

        value = json.loads(template.read_text())
        value["url"] = {"invalid": "url"}
        content = encode(value)
        ref = hashlib.sha256(content.encode()).hexdigest()
        p = templates / (ref + ".json")
        p.write_text(content)
        p.chmod(0o600)
        raw["request_ref"] = raw["operation"]["request_ref"] = ref
        raw["id"] = digest(canonical({k: v for k, v in raw.items() if k != "id"}))
    elif mutation == "profile":
        from magic_scraper.batch_spec import digest
        from magic_scraper.recipes import canonical

        raw["profile_identity"] = "another-profile"
        raw["id"] = digest(canonical({k: v for k, v in raw.items() if k != "id"}))
    path.write_text(json.dumps(raw) + "\n")
    req = request(path, templates)
    if mutation == "scope":
        req.discovery.url = "https://different.test/"
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: pytest.fail("Unexpected request"))
    ) as client:
        with pytest.raises(ValueError):
            await acquire_site(req, tmp_path / "out", client=client)


async def test_exact_generic_read_grant_and_mutation_rejection(tmp_path):
    payloads = [{"filter": "north", "pagination": {"page": 1}}, {"query": "mutation { deleteThing }"}]
    d, path, templates = await capture_inputs(
        tmp_path, payloads, endpoint="/search", responses=[{"items": [{"id": 1}]}] * 2
    )
    for capture in d.captures.values():
        args = CaptureCompileRequest(capture=capture, requests_dir=str(templates))
        if capture.operation.effect == "write":
            with pytest.raises(ValueError):
                compile_capture(args.model_copy(update={"allow_read_post": True}))
        else:
            with pytest.raises(ValueError):
                compile_capture(args)
            assert compile_capture(args.model_copy(update={"allow_read_post": True})).method == "POST"
    req = request(path, templates)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler(Counter()))) as client:
        result = await acquire_site(req, tmp_path / "out", client=client)
    assert result["issues"] == 2
    assert not any(j["kind"] == "api" for j in rows(tmp_path / "out/jobs.jsonl"))


async def test_request_capture_bound_is_explicit(tmp_path):
    d, path, _ = await capture_inputs(tmp_path, [body(str(i)) for i in range(25)], limit=1)
    assert len(rows(path)) == 20
    assert any(x["reason"] == "capture_variant_limit" for x in d.deferred)
    assert d.report()["coverage"]["capture_incomplete"]


async def test_private_url_replays_from_template_without_public_token(tmp_path):
    _, path, templates = await capture_inputs(tmp_path, [body()], endpoint="/graphql?token=fixture-secret")
    raw = rows(path)[0]
    assert "fixture-secret" not in path.read_text()
    recipe = compile_capture(CaptureCompileRequest(capture=raw, requests_dir=str(templates)))
    assert "fixture-secret" in recipe.url
    req = request(path, templates)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler(Counter()))) as client:
        result = await acquire_site(req, tmp_path / "out", client=client)
    assert result["pipeline_exhausted"]
    assert "fixture-secret" not in (tmp_path / "out/jobs.jsonl").read_text()


async def test_appended_captures_do_not_repeat_existing_filter_job(tmp_path):
    _, path, templates = await capture_inputs(tmp_path, [body()])
    req, hits, out = request(path, templates), Counter(), tmp_path / "out"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler(hits))) as client:
        assert (await acquire_site(req, out, client=client))["pipeline_exhausted"]
        _, new_path, new_templates = await capture_inputs(tmp_path / "more", [body("south")])
        from magic_scraper.captures import CaptureImport

        req.capture_imports.append(CaptureImport(path=str(new_path), requests_dir=str(new_templates)))
        assert (await acquire_site(req, out, client=client))["pipeline_exhausted"]
    assert sum(n for (method, _), n in hits.items() if method == "POST") == 6


async def test_capture_capacity_failure_rolls_back_input_and_can_resume(tmp_path):
    _, path, templates = await capture_inputs(tmp_path)
    req, out = request(path, templates, max_jobs=1), tmp_path / "out"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler(Counter()))) as client:
        with pytest.raises(ValueError, match="job_limit"):
            await acquire_site(req, out, client=client)
        result = await acquire_site(req.model_copy(update={"max_jobs": 10}), out, client=client)
    assert result["pipeline_exhausted"]


async def test_browser_job_scope_cannot_grant_an_unrelated_seed(tmp_path):
    req = AcquisitionRequest(discovery={"url": BASE}, browser_jobs=[{"url": "https://outside.test/"}])
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: pytest.fail("Unexpected request"))
    ) as client:
        with pytest.raises(ValueError, match="outside discovery scope"):
            await acquire_site(req, tmp_path, client=client)


async def test_managed_template_corruption_detected_on_completed_reuse(tmp_path):
    _, path, templates = await capture_inputs(tmp_path, [body()])
    req, out = request(path, templates), tmp_path / "out"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler(Counter()))) as client:
        result = await acquire_site(req, out, client=client)
        assert result["pipeline_exhausted"]
        next((out / "requests").iterdir()).write_text("{}")
        with pytest.raises(ValueError, match="integrity"):
            await acquire_site(req, out, client=client)


async def test_child_completion_before_handoff_interruption_reuses_dataset(tmp_path, monkeypatch):
    _, path, templates = await capture_inputs(tmp_path, [body()])
    req, out, hits = request(path, templates), tmp_path / "out", Counter()
    original = Acquisition.capture_result

    def stop(self, job, result):
        if job["kind"] == "api":
            raise asyncio.CancelledError()
        return original(self, job, result)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler(hits))) as client:
        monkeypatch.setattr(Acquisition, "capture_result", stop)
        with pytest.raises(asyncio.CancelledError):
            await acquire_site(req, out, client=client)
        before = sum(n for (method, _), n in hits.items() if method == "POST")
        monkeypatch.setattr(Acquisition, "capture_result", original)
        result = await acquire_site(req, out, client=client)
    assert result["pipeline_exhausted"]
    assert before == 3 == sum(n for (method, _), n in hits.items() if method == "POST")


@pytest.fixture
def browser_site():
    hits = Counter()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send(self, raw, kind):
            raw = raw.encode()
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            hits["GET", self.path] += 1
            # No API URL in static markup: endpoint assembled by the click handler.
            script = (
                "async function choose(region){let q="
                + json.dumps(QUERY)
                + "; await fetch('/'+['graph','ql'].join(''),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({query:q,variables:{region,first:2,after:null}})}); document.querySelector('#state').textContent=region;}"
            )
            self.send(
                '<title>Capture fixture</title><button onclick="choose(\'north\')">Show North</button><button onclick="choose(\'south\')">Show South</button><div id="state">Choose</div><script>'
                + script
                + "</script>",
                "text/html",
            )

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            hits["POST", payload["variables"]["region"], payload["variables"]["after"]] += 1
            self.send(json.dumps(data(payload)), "application/json")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", hits
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


async def test_real_browser_workflow_captures_both_filters_and_resumes(tmp_path, browser_site):
    url, hits = browser_site
    req = AcquisitionRequest(
        discovery={
            "url": url,
            "conventional_documents": False,
            "respect_robots": False,
            "allow_private": True,
            "delay": 0,
            "max_depth": 0,
            "max_assets": 0,
            "probe_apis": False,
        },
        browser_jobs=[
            {
                "url": url,
                "browser": "chromium",
                "static_discovery": False,
                "follow_links": False,
                "max_action_depth": 1,
                "max_branches_per_run": 1,
                "max_scroll_steps": 0,
                "delay": 0,
                "settle_ms": 50,
                "settle_timeout": 0.2,
            }
        ],
        harvest={"delay": 0},
        follow_record_links=False,
    )
    for _ in range(10):
        result = await acquire_site(req, tmp_path)
        if result["pipeline_exhausted"]:
            break
    assert result["pipeline_exhausted"], result
    jobs = rows(tmp_path / "jobs.jsonl")
    apis = [j for j in jobs if j["kind"] == "api"]
    assert len(apis) == 2
    assert sum(j["result"]["records"] for j in apis) == 10
    browser = next(j for j in jobs if j["kind"] == "browser")
    assert browser["attempts"] >= 2
    assert len(rows(Path(browser["artifacts"]["captures"]["path"]))) == 2
    sources = [a["source"] for a in rows(tmp_path / "associations.jsonl") if "capture" in a["source"]]
    assert len(sources) == len({s["capture"] for s in sources}) == 2
    before = dict(hits)
    again = await acquire_site(req, tmp_path)
    assert again["requests_this_run"] == again["stages_this_run"] == 0 and dict(hits) == before
