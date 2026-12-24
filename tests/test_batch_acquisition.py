"""Exercise the same acquisition choices through standalone, batch, and saved reads."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from magic_scraper import keychain_results
from magic_scraper.cli import parser
from magic_scraper.keychain import read_result, run_tool, scrape_batch
from magic_scraper.models import DiscoveryRequest
from magic_scraper.page_recipes import record_recipe
from magic_scraper.page_scrape import scrape_pages
from magic_scraper.transport import Transport


@pytest.fixture(autouse=True)
def runs(monkeypatch, tmp_path):
    monkeypatch.setattr(keychain_results, "ROOT", tmp_path / "runs")


@pytest.mark.parametrize("scope,html", [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("cached", [False, True])
async def test_relocated_rules(scope, html, cached):
    seen = []

    def handler(request):
        seen.append((request.url.host, request.url.path))
        if request.url.host == "old.test" and request.url.path == "/robots.txt":
            return httpx.Response(301, headers={"location": "https://new.test/robots.txt?token=never-log"})
        if request.url.host == "new.test":
            if html:
                return httpx.Response(200, html="<html><body>Shop moved</body></html>")
            return httpx.Response(200, text="User-agent: *\nAllow: /")
        return httpx.Response(200, json={"rows": [{"sku": "A"}]})

    policy = DiscoveryRequest(
        url="https://old.test/item",
        allow_private=True,
        delay=0,
        allowed_hosts=["new.test"] if scope else [],
        max_pages=1,
    )
    if cached:
        record_recipe(
            policy.url,
            kind="html",
            method="browser_json",
            source_tier="api_json",
            rows=[{"sku": "A"}],
            api_url="https://old.test/api",
            row_path="/rows",
        )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        res = await scrape_pages(policy, transport=Transport(policy, client=client), use_memory=cached)
    saved = keychain_results.load_index(keychain_results.run_path(res["run_id"]))
    assert "never-log" not in json.dumps([res, saved])
    expected = [("old.test", "/robots.txt")]
    if scope:
        expected.append(("new.test", "/robots.txt"))
    assert seen == [*expected, ("old.test", "/api" if cached else "/item")]
    assert res["status"] == "ok" and res["stop"] == "no_next_link" and res["pages"] == 1
    assert res["preview"]["records"] == [{"sku": "A"}]
    if scope and not html:
        assert "recovery" not in res
    else:
        assert saved["recovery"] == res["recovery"]
        assert res["recovery"]["redirect_host"] == "new.test"
        assert res["recovery"]["redirect_to_rules"] is True
        assert res["recovery"]["state"] == ("invalid_rules_response" if html else "out_of_scope")


@pytest.mark.parametrize("failure", ["server_error", "network_error", "truncated"])
async def test_incomplete_rules_stop_before_fetching_a_document(failure):
    def handler(request):
        assert request.url.path == "/robots.txt"
        if failure == "network_error":
            raise httpx.ReadError("sensitive network detail")
        if failure == "server_error":
            return httpx.Response(503, headers={"retry-after": "300"})
        return httpx.Response(200, text="User-agent: *\n#" + " " * 1100 + "\nDisallow: /item")

    policy = DiscoveryRequest(
        url="https://shop.test/item", allow_private=True, delay=0, max_pages=1, max_response_bytes=1024
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        res = await scrape_pages(policy, transport=Transport(policy, client=client), use_memory=False)
    assert res["stop"] == "robots_unavailable" and res["pages"] == 0
    assert res["recovery"]["state"] == failure
    assert "sensitive network detail" not in json.dumps(res)
    if failure == "network_error":
        assert res["recovery"]["error"] == "ReadError"


async def test_document_recovery_takes_priority_over_unusable_rules():
    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(200, html="<html>maintenance</html>")
        return httpx.Response(401)

    policy = DiscoveryRequest(url="https://shop.test/item", allow_private=True, delay=0, max_pages=1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        res = await scrape_pages(policy, transport=Transport(policy, client=client), use_memory=False)
    assert res["stop"] == "authentication_required"
    assert res["recovery"]["action"] == "interactive_verification"
    assert "state" not in res["recovery"]
    assert res["recovery"]["rules"]["state"] == "invalid_rules_response"


@pytest.mark.parametrize(
    "status,stop,action",
    [(403, "challenge", "interactive_verification"), (429, "rate_limited", "wait_for_cooldown")],
)
async def test_access_hold_on_rules_is_not_a_document_response(status, stop, action, monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from magic_scraper import page_scrape

    @asynccontextmanager
    async def runtime(mode):
        yield SimpleNamespace(selected=mode)

    def handler(request):
        assert request.url.path == "/robots.txt"
        headers = {"CF-Mitigated": "challenge"} if status == 403 else {"Retry-After": "300"}
        return httpx.Response(status, headers=headers)

    monkeypatch.setattr(page_scrape, "BrowserRuntime", runtime)
    policy = DiscoveryRequest(
        url="https://shop.test/item", allow_private=True, delay=0, max_pages=1, browser="chromium"
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        res = await scrape_pages(
            policy, transport=Transport(policy, client=client), use_memory=False, force_render=True
        )
    assert res["stop"] == stop and res["requests"] == 1
    assert res["recovery"]["action"] == action
    assert res["recovery"]["rules"] == {"state": stop, "status_code": status}
    assert res["rendering"]["document_requests"] == 0
    if stop == "challenge":
        assert res["rendering"]["challenge_stage"] == "rules_response"


def test_cli_accepts_exact_hosts_and_request_budget():
    args = parser().parse_args(
        [
            "scrape",
            "https://one.test",
            "--allow-host",
            "two.test",
            "--allow-host",
            "three.test",
            "--timeout",
            "19",
        ]
    )
    assert args.allowed_hosts == ["two.test", "three.test"] and args.timeout == 19


async def test_saved_candidate_is_offline_and_separate(tmp_path):
    link = "https://shop.test/Blue-Linen-Cushion/dp/X123456789"
    path = tmp_path / "before.html"
    path.write_text(f"""<link rel="canonical" href="{link}">
        <input name="ASIN" value="X123456789">
        <table><tr><th>ASIN</th><td>X123456789</td></tr></table>""")
    result = await run_tool(
        "extract_saved_html", dict(html_file=str(path), source_url="https://shop.test/dp/X123456789")
    )
    assert result["requests"] == 0
    read = await read_result(result["run_id"], "canonical_candidates", verify_full=True)
    assert read["rows"] == [
        dict(url=link, identifier="X123456789", declaration="link[rel=canonical]", live_verified=False)
    ]


async def test_rendered_batch_reports_missing_fields_even_after_redirect():
    pw = pytest.importorskip("playwright.async_api")
    async with pw.async_playwright() as p:
        if not Path(p.chromium.executable_path).is_file():
            pytest.skip("Chromium unavailable")
    hits = []

    async def handle(reader, writer):
        try:
            request = await reader.readuntil(b"\r\n\r\n")
            path = request.split()[1].decode()
            hits.append((path, b"sec-fetch-dest: document" in request.lower()))
            code = "200 OK"
            extra = ""
            mime = "text/html"
            if path == "/robots.txt":
                mime = "text/plain"
                body = "User-agent: *\nAllow: /"
            elif path == "/old":
                code = "301 Moved Permanently"
                extra = "Location: /product\r\n"
                body = ""
            elif path == "/absent":
                code = "404 Not Found"
                body = "gone"
            else:
                offer = '<span itemprop="price">8.50</span>' if path == "/product" else ""
                body = f"""<main><div itemscope itemtype="https://schema.org/Product">
                 <h1>Tea</h1><i itemprop="sku">A-7</i></div></main>
                 <script>document.querySelector('div').insertAdjacentHTML("beforeend",'{offer}')</script>"""
            data = body.encode()
            writer.write(
                f"HTTP/1.1 {code}\r\nContent-Type: {mime}\r\n{extra}Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode()
                + data
            )
            await writer.drain()
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()

    async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
        root = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        urls = [root + p for p in ["/old", "/unpriced", "/absent"]]
        res = await scrape_batch(
            urls=urls, allow_private=True, render="always", want=["price", "sku"], timeout=12
        )
    assert res["processed"] == 3
    assert res["sources_with_records"] == 2 and res["sources_with_all_fields"] == 1
    assert res["populated"] == {"sku": 2, "price": 1}
    sources = (await read_result(res["run_id"], "sources", verify_full=True))["rows"]
    assert [s["missing_fields"] for s in sources] == [[], ["price"], ["price", "sku"]]
    assert sources[0]["requested_url"] == urls[0] and sources[0]["url"] == root + "/product"
    assert [s["rendering"]["document_requests"] for s in sources] == [2, 1, 1]
    assert [u for u, doc in hits if doc] == ["/old", "/product", "/unpriced", "/absent"]
    assert sources[-1]["errors"][0]["status_code"] == 404
