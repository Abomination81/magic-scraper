"""Offline re-extraction must not fetch, export private inputs, or rewrite its baseline."""

import asyncio
import json
import socket
from pathlib import Path

import httpx
import pytest

from magic_scraper import keychain_results as store
from magic_scraper.keychain import read_result, scrape
from magic_scraper.models import DiscoveryRequest
from magic_scraper.page_scrape import scrape_pages
from magic_scraper.transport import Transport
from magic_scraper import page_replay


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "ROOT", tmp_path / "runs")


async def capture(html, **kwargs):
    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, html=html, headers={"Set-Cookie": "secret=never-retain"})

    policy = DiscoveryRequest(
        url="https://shop.test/item/mug", allow_private=True, delay=0, browser="off", max_pages=1
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await scrape_pages(
            policy, transport=Transport(policy, client=client), use_memory=False, **kwargs
        )


HTML = """<main><h1>Tea</h1><article><b>M7</b><span>12.50</span></article></main>
<input type="password" value="never-retain"><input type="hidden" name="csrf" value="never-retain">
<script nonce="never-retain">window.private='never-retain'</script>
<textarea>never-retain</textarea><a href="/p?token=never-retain">Shop</a>
<script type="application/json">{"authToken":"never-retain","csrf":"never-retain"}</script>"""
CSS = dict(row="article", fields={"sku": "b", "price": "span"})


@pytest.mark.parametrize("fast", [True, False])
async def test_compare_offline_and_capture_is_private(monkeypatch, fast):
    original = await capture(HTML, capture_replay=True, fast_css=fast, **CSS)
    run_id = original["run_id"]
    path = store.run_path(run_id)
    assert "replay" not in original["sections"]
    assert "never-retain" not in (path / "replay.json").read_text()
    assert not (path / "replay.json").stat().st_mode & 0o077
    before = {p.name: p.read_bytes() for p in path.iterdir()}

    def deny(*args, **kwargs):
        pytest.fail("unexpected network access")

    monkeypatch.setattr(socket, "getaddrinfo", deny)
    assert (await read_result(run_id, replay=True))["status"] == "unchanged"
    normal = page_replay.extract_page

    def changed(*args, **kwargs):
        page = normal(*args, **kwargs)
        page.sections["records"][0]["price"] = "99"
        return page

    monkeypatch.setattr(page_replay, "extract_page", changed)
    result = await read_result(run_id, replay=True)
    assert result["status"] == "changed" and result["requests"] == 0
    assert result["differences"] == [dict(section="records", offset=0, change="modified", fields=["price"])]
    assert {p.name: p.read_bytes() for p in path.iterdir()} == before


async def test_snapshot_integrity_and_opt_in():
    old = await capture(HTML, **CSS)
    assert "replay" not in old and not (store.run_path(old["run_id"]) / "replay.json").exists()
    assert (await read_result(old["run_id"], replay=True))["reason"] == "not_captured"
    active = await capture(HTML, **CSS, capture_replay=True)
    path = store.run_path(active["run_id"]) / "replay.json"
    path.write_bytes(path.read_bytes().replace(b"12.50", b"22.50"))
    with pytest.raises(ValueError, match="snapshot changed"):
        await read_result(active["run_id"], replay=True)
    with pytest.raises(ValueError, match="filtering"):
        await read_result(active["run_id"], section="records", replay=True)


@pytest.mark.parametrize(
    "options",
    [
        {"access_profile": "customer"},
        {"max_pages": 2},
        {"actions": [{"kind": "fill", "selector": "input", "value": "private"}]},
    ],
)
async def test_public_single_page_only(options):
    with pytest.raises(ValueError, match="one public page"):
        await scrape("https://shop.invalid/", capture_replay=True, **options)


async def test_strict_holds_are_reproduced():
    item = await capture(HTML, **CSS, capture_replay=True, strict=True, required_fields=["condition"])
    assert not item["strict"]["accepted"]
    result = await read_result(item["run_id"], replay=True)
    assert result["status"] == "unchanged" and "records" not in result


async def test_rendered_snapshot_survives_server_shutdown():
    p = pytest.importorskip("playwright.async_api")
    async with p.async_playwright() as pw:
        if not Path(pw.chromium.executable_path).is_file():
            pytest.skip("Chromium unavailable")
    calls = []

    async def serve(reader, writer):
        try:
            raw = await reader.readuntil(b"\r\n\r\n")
            target = raw.split()[1]
            calls.append(target)
            if target == b"/robots.txt":
                data, mime = b"User-agent: *\nAllow: /", "text/plain"
            elif target == b"/data":
                data = json.dumps(
                    {
                        "meta": {
                            "micro_marking": {
                                "product": {"slug": "mug", "name": "Mug", "code": "M-7", "price": "12.50"}
                            }
                        }
                    }
                ).encode()
                mime = "application/json"
            else:
                data = b"""<main>pending</main><script>fetch('/data').then(r=>r.json()).then(()=>document.querySelector('main').innerText='ready')</script>"""
                mime = "text/html"
            writer.write(
                f"HTTP/1.1 200 OK\r\nContent-Type: {mime}\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode()
                + data
            )
            await writer.drain()
        finally:
            writer.close()

    async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/item/mug"
        res = await scrape(
            url,
            render="always",
            capture_replay=True,
            allow_private=True,
            want=["sku", "price"],
            use_memory=False,
        )
    assert res["preview"]["records"] == [{"sku": "M-7", "price": "12.50"}]
    assert res["replay"]["rendered_sha256"] != res["replay"]["source_sha256"]
    assert (await read_result(res["run_id"], replay=True))["status"] == "unchanged"
    assert calls == [b"/robots.txt", b"/item/mug", b"/data"]


async def test_hydration_is_data_only_and_nested_secrets_are_removed(monkeypatch):
    html = """<main hx-headers='{"X-CSRF-Token":"NEVERONE"}'
        data-config='{"apiKey":"NEVERTWO"}' title="Ready? Yes!">Mug</main>
        <script>window.__PRELOADED_STATE__ = {"products":[{"id":1,"name":"Blue"},
        {"id":2,"name":"Red"}],"next":"/checkout?token=NEVERTHREE","password":"NEVERFOUR"};
        runCode("NEVERFIVE");</script>"""
    res = await capture(html, capture_replay=True, want=["id", "name"], strict=True)
    assert res["preview"]["records"] == [{"id": 1, "name": "Blue"}, {"id": 2, "name": "Red"}]
    rid = res["run_id"]
    body = (store.run_path(rid) / "replay.json").read_text()
    assert "NEVER" not in body and "Ready? Yes!" in body
    assert (await read_result(rid, replay=True))["status"] == "unchanged"
    original = page_replay.extract_page

    def drift(*args, **kwargs):
        page = original(*args, **kwargs)
        page.sections["records"][0]["id"] = True
        return page

    monkeypatch.setattr(page_replay, "extract_page", drift)
    change = await read_result(rid, replay=True)
    assert change["status"] == "changed" and change["differences"][0]["fields"] == ["id"]


async def test_private_state_not_replayed_as_false_regression():
    html = "<article><select><option selected>Blue</option></select></article>"
    res = await capture(html, row="article", fields={"color": "option[selected]"}, capture_replay=True)
    assert res["preview"]["records"] == [{"color": "Blue"}]
    assert res["replay"]["status"] == "unavailable"
    assert not (store.run_path(res["run_id"]) / "replay.json").exists()


async def test_replay_batch_checks_children_and_reports_unavailable(monkeypatch):
    from magic_scraper.page_batch import merge

    children = [await capture(HTML, capture_replay=True, **CSS) for _ in range(2)]
    result = merge(children, {}, CSS["fields"])
    assert result["replay"] == {"status": "batch", "captured": 2, "sources": 2}
    unchanged = await read_result(result["run_id"], replay=True)
    assert unchanged["counts"] == {"unchanged": 2} and unchanged["requests"] == 0
    failed = dict(url="https://shop.test/missing", status="failed", stop="not_found")
    batch = merge([failed, children[1]], {}, CSS["fields"])
    partial = await read_result(batch["run_id"], replay=True)
    assert partial["status"] == "partial"
    assert partial["sources"][0]["reason"] == "not_found"
    original = page_replay.extract_page

    def changed(*args, **kwargs):
        page = original(*args, **kwargs)
        page.sections["records"][0]["sku"] = "XY"
        return page

    monkeypatch.setattr(page_replay, "extract_page", changed)
    check = await read_result(batch["run_id"], replay=True)
    assert check["status"] == "changed"
    assert check["sources"][1]["changed_rows"]["records"] == 1
    child = store.run_path(children[1]["run_id"])
    (child / "replay.json").write_text("{}")
    with pytest.raises(ValueError, match="invalid replay snapshot"):
        await read_result(batch["run_id"], replay=True)


async def test_snapshot_preserves_only_event_identifiers_and_drops_url_credentials():
    html = """<article><b>book</b><span>12.50</span></article>
    <img src="https://visitor:NEVERONE@example.org/book.jpg">
    <script>var eventID = "EVT7";
    var tracking = {eventId:"EVT7", address:"NEVERTWO", visitor:"NEVERTHREE"};</script>"""
    result = await capture(html, capture_replay=True, **CSS)
    path = store.run_path(result["run_id"])
    snapshot = json.loads((path / "replay.json").read_text())["html"]
    assert "NEVER" not in snapshot
    assert "https://example.org/book.jpg" in snapshot
    assert snapshot.count("EVT7") == 2
