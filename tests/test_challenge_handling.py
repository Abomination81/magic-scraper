"""Offline checks for stopping at HTTP verification pages without processing their content."""

import json

import httpx
import pytest

from magic_scraper import keychain_results as store
from magic_scraper import page_scrape
from magic_scraper.keychain import read_result
from magic_scraper.models import DiscoveryRequest
from magic_scraper.page_recipes import record_recipe
from magic_scraper.transport import Transport, classify


BLOCKED = """<html><title>Verify you are human</title>
<form method="post" action="/submit"><div class="h-captcha"></div></form>
<table><tr><th>name</th></tr><tr><td>not-a-record</td></tr></table>
<a href="/unexpected" rel="next">Next</a></html>"""
START = "https://fixture.test/catalog"


@pytest.mark.parametrize(
    "fragment,state",
    [
        (
            "<h4>Click the button below to continue shopping</h4><button>Continue shopping</button>",
            "challenge",
        ),
        ("<h1>A verificar o seu browser ...</h1><p>Estamos a verificar que não é um robô.</p>", "challenge"),
        ('<iframe title="error">Request unsuccessful. Incapsula incident ID: 123-456</iframe>', "forbidden"),
    ],
)
def test_http_200_access_prompts_are_not_products(fragment, state):
    assert classify(200, fragment, "text/html") == state
    assert classify(200, "<pre>" + fragment + "</pre>", "text/html") == "accessible"
    assert classify(200, "<button>Continue shopping</button>", "text/html") == "accessible"
    assert classify(200, json.dumps([fragment]), "application/json") == "accessible"


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "ROOT", tmp_path / "runs")

    def unexpected_browser(*args, **kwargs):
        pytest.fail("An HTTP access stop must not start a browser")

    monkeypatch.setattr(page_scrape, "BrowserRuntime", unexpected_browser)


async def read_fixture(handler, **kwargs):
    request = DiscoveryRequest(url=START, browser="auto", allow_private=True, delay=0, max_pages=3)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await page_scrape.scrape_pages(request, transport=Transport(request, client=client), **kwargs)


@pytest.mark.parametrize("status", [200, 403])
async def test_verification_page_never_becomes_a_dataset(status):
    def handler(req):
        assert req.method == "GET"
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        assert str(req.url) == START
        return httpx.Response(status, html=BLOCKED)

    result = await read_fixture(handler)
    assert result["status"] == "failed" and result["stop"] == "challenge"
    assert result["pages"] == 0 and "run_id" not in result
    assert result["recovery"]["action"] == "interactive_verification"
    assert "not-a-record" not in json.dumps(result)


async def test_challenge_on_cached_endpoint_keeps_original_http_evidence():
    endpoint = "https://fixture.test/api/items"
    record_recipe(
        START,
        kind="html",
        method="browser_json",
        source_tier="api_json",
        rows=[{"id": 1}],
        api_url=endpoint,
        row_path="/items",
    )

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        assert str(req.url) == endpoint
        return httpx.Response(403, headers={"cf-mitigated": "challenge"})

    result = await read_fixture(handler)
    assert result["stop"] == "challenge"
    assert result["errors"] == [{"url": endpoint, "status_code": 403, "reason": "challenge"}]
    assert result["recovery"]["action"] == "interactive_verification"


@pytest.mark.parametrize("suffix", ["", "?token=private-fixture-value"])
async def test_interrupted_read_keeps_prior_rows_and_protects_continuation(suffix):
    path = store.start_run()
    store.save_index(path, {"status": "ok"}, store.write_sections(path, {"records": [{"id": 1}, {"id": 2}]}))
    visited = []

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        visited.append(req.url.path)
        if req.url.path == "/catalog":
            return httpx.Response(200, json={"items": [{"id": 1}], "next": "/page2" + suffix})
        return httpx.Response(200, html=BLOCKED)

    result = await read_fixture(handler, since_run=path.name, key_field="id")
    assert visited == ["/catalog", "/page2"]
    assert result["status"] == "partial" and result["stop"] == "challenge"
    assert result["delta"]["removed"] is None and "removed_records" not in result["sections"]
    assert (await read_result(result["run_id"], "records"))["rows"] == [{"id": 1}]
    if suffix:
        assert "continuation" not in result
    else:
        assert result["continuation"]["url"] == "https://fixture.test/page2"
    saved = store.run_path(result["run_id"])
    for file in saved.iterdir():
        assert b"private-fixture-value" not in file.read_bytes()
        assert b"not-a-record" not in file.read_bytes()


@pytest.mark.parametrize(
    "mime,body",
    [
        ("application/json", '{"example":"verify you are human <html>"}'),
        ("text/csv", "field,example\n1,verify you are human <html>\n"),
        ("text/html", "<html><title>Help</title><article><code>Verify you are human</code></article></html>"),
        ("text/html", '<html><title>Contact us</title><form><div class="h-captcha"></div></form></html>'),
    ],
)
def test_ordinary_data_is_not_a_verification_page(mime, body):
    assert classify(200, body, mime) == "accessible"
    assert classify(200, body, mime, {"cf-mitigated": "challenge"}) == "challenge"


@pytest.mark.parametrize("mime", ["text/html", "application/json", "text/csv"])
def test_html_access_stop_survives_incorrect_mime_and_embedded_example(mime):
    body = "<!doctype html><html><h1>Verify you are human</h1><pre><code>help</code></pre></html>"
    assert classify(200, body, mime) == "challenge"
    assert classify(401, body, mime) == "authentication_required"
    assert classify(429, body, mime) == "rate_limited"
