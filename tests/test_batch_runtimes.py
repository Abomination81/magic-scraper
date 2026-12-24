"""Batch browser ownership, observed on loopback and with controlled failure points."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from magic_scraper import batch_runtimes, captcha, keychain_results, page_batch
from magic_scraper.browser_document import ChromiumDocuments
from magic_scraper.browser_runtime import BrowserRuntime
from magic_scraper.keychain import read_result


@pytest.fixture(autouse=True)
def runs(monkeypatch, tmp_path):
    monkeypatch.setattr(keychain_results, "ROOT", tmp_path / "runs")


async def batch(urls, render="always", access_profile="", **kwargs):
    return await page_batch.batch(
        urls, "", "", 0, 25, "main", {"value": "#value"}, render, [], True, access_profile, **kwargs
    )


async def test_localhost_reuses_chromium_but_never_context_or_storage(monkeypatch):
    pw = pytest.importorskip("playwright.async_api")
    async with pw.async_playwright() as api:
        if not Path(api.chromium.executable_path).is_file():
            pytest.skip("Chromium unavailable")

    launches, contexts, requests = [], [], []
    enter = BrowserRuntime.__aenter__
    setup = ChromiumDocuments._setup_page

    async def observe_launch(self):
        runtime = await enter(self)
        launches.append((runtime, runtime.browser))
        return runtime

    async def observe_context(self):
        await setup(self)
        contexts.append((self.context, list(self.runtime.browser.contexts)))

    monkeypatch.setattr(BrowserRuntime, "__aenter__", observe_launch)
    monkeypatch.setattr(ChromiumDocuments, "_setup_page", observe_context)

    async def handle(reader, writer):
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            path = headers.split()[1].decode()
            requests.append((path, b"\r\ncookie:" in headers.lower()))
            if path == "/robots.txt":
                mime, body = "text/plain", "User-agent: *\nAllow: /"
            else:
                mime = "text/html"
                body = """<!doctype html><main><span id="value">pending</span></main>
                <script>
                const fresh = !document.cookie && !localStorage.previous && !sessionStorage.previous;
                document.cookie = "seen=yes; path=/";
                localStorage.previous = sessionStorage.previous = "yes";
                const written = document.cookie.includes("seen=yes") &&
                    localStorage.previous && sessionStorage.previous;
                document.querySelector("#value").textContent = fresh && written ? location.pathname : "dirty";
                </script>"""
            data = body.encode()
            writer.write(
                f"HTTP/1.1 200 OK\r\nContent-Type: {mime}\r\nContent-Length: {len(data)}\r\n"
                "Connection: close\r\n\r\n".encode()
                + data
            )
            await writer.drain()
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()

    async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
        root = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        paths = ["/first", "/second", "/third"]
        result = await batch([root + path for path in paths], capture_replay=True)
    assert result["status"] == "ok", result
    assert result["preview"] == [{"value": path} for path in paths]
    sources = (await read_result(result["run_id"], "sources", verify_full=True))["rows"]
    assert len(sources) == 3
    for source in sources:
        child = keychain_results.load_index(keychain_results.run_path(source["run_id"]))
        assert source["replay"] == child["replay"]
        assert source["replay"]["status"] == "saved"
    assert len(launches) == 1
    assert len(contexts) == len({id(context) for context, _ in contexts}) == 3
    assert all(active == [context] for context, active in contexts)
    assert not any(cookie for _, cookie in requests)
    runtime, browser = launches[0]
    assert not browser.is_connected() and runtime.browser is None and runtime.playwright is None


@pytest.fixture
def launched(monkeypatch):
    instances = []

    class Runtime:
        def __init__(self, mode):
            assert mode == "chromium"
            self.connected = True
            self.browser = SimpleNamespace(contexts=[], is_connected=lambda: self.connected)
            self.closed = 0

        async def __aenter__(self):
            instances.append(self)
            return self

        async def __aexit__(self, *_):
            await asyncio.sleep(0)
            self.closed += 1
            self.connected = False

    monkeypatch.setattr(batch_runtimes, "BrowserRuntime", Runtime)
    return instances


ROOT = "http://127.0.0.1:8190"
PAIR = [ROOT + "/one", ROOT + "/two"]


@pytest.mark.parametrize("failure", ["dirty", "disconnected", "exception", "failed"])
async def test_bad_runtime_is_closed_before_next_job(monkeypatch, launched, failure):
    async def scrape(request, *, browser_factory, **kwargs):
        async with browser_factory("chromium") as runtime:
            if request.url == PAIR[0]:
                if failure == "dirty":
                    runtime.browser.contexts.append(object())
                elif failure == "disconnected":
                    runtime.connected = False
                elif failure == "exception":
                    raise OSError("read failed")
                else:
                    return {"status": "failed", "stop": "render_failed"}
            else:
                assert launched[0].closed == 1
        return {"status": "ok", "stop": "selection_read"}

    monkeypatch.setattr(page_batch, "scrape_pages", scrape)
    await batch(PAIR)
    assert [runtime.closed for runtime in launched] == [1, 1]


async def test_three_exclusive_workers_inherit_batch_deadline(monkeypatch, launched):
    active = set()
    full = asyncio.Event()
    outer = captcha._limits.get()

    async def scrape(request, *, browser_factory, **kwargs):
        limits = captcha._limits.get()
        assert limits[:-1] == outer and len(limits) == len(outer) + 1
        assert 0 < limits[-1].timeout.when() - asyncio.get_running_loop().time() <= 90
        async with browser_factory("chromium") as runtime:
            assert runtime not in active
            active.add(runtime)
            if len(active) == 3:
                full.set()
            await asyncio.wait_for(full.wait(), 2)
            await asyncio.sleep(0)
            active.remove(runtime)
        return {"status": "ok", "stop": "selection_read"}

    monkeypatch.setattr(page_batch, "scrape_pages", scrape)
    await batch([f"http://127.0.0.1:{port}/one" for port in range(8100, 8107)])
    assert [runtime.closed for runtime in launched] == [1, 1, 1]
    assert not active


@pytest.mark.parametrize("cancel", [True, False])
async def test_batch_drains_workers_and_disposes_idle_and_active(monkeypatch, launched, cancel):
    active, ready, settled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    urls = [ROOT + "/done", "http://127.0.0.1:8191/busy", ROOT + "/last"]

    async def scrape(request, *, browser_factory, **kwargs):
        if request.url == urls[2]:
            ready.set()
            if not cancel:
                raise RuntimeError("job error")
            await asyncio.Future()
        async with browser_factory("chromium"):
            if request.url == urls[0]:
                await active.wait()
            if request.url == urls[1]:
                active.set()
                try:
                    await asyncio.Future()
                finally:
                    await asyncio.sleep(0)
                    settled.set()
        return {"status": "ok", "stop": "selection_read"}

    monkeypatch.setattr(page_batch, "scrape_pages", scrape)
    task = asyncio.create_task(batch(urls))
    await asyncio.wait_for(ready.wait(), 2)
    if cancel:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
        await asyncio.wait_for(task, 2)
    assert settled.is_set()
    assert [runtime.closed for runtime in launched] == [1, 1]


@pytest.mark.parametrize(
    "render,profile,urls",
    [("auto", "", PAIR), ("off", "", PAIR), ("always", "private", PAIR), ("always", "", PAIR[:1])],
)
async def test_unpooled_calls_keep_default_factory(monkeypatch, render, profile, urls):
    calls = []

    async def scrape(request, **kwargs):
        calls.append(request.url)
        assert "browser_factory" not in kwargs and "capture_replay" not in kwargs
        return {"status": "ok", "stop": "selection_read"}

    monkeypatch.setattr(page_batch, "scrape_pages", scrape)
    await batch(urls, render, profile)
    assert calls == urls


@pytest.mark.parametrize("render", ["always", "off"])
async def test_replay_opt_in_and_child_receipts(monkeypatch, render):
    calls = []
    receipt = {"run_id": "local-fixture"}

    async def scrape(request, *, capture_replay, **kwargs):
        assert capture_replay is True
        calls.append(request.url)
        result = {"status": "ok", "stop": "selection_read"}
        if request.url == PAIR[0]:
            result["replay"] = receipt
        return result

    monkeypatch.setattr(page_batch, "scrape_pages", scrape)
    with pytest.raises(ValueError, match="access_profile"):
        await batch(PAIR, render, "private", capture_replay=True)
    assert not calls
    result = await batch(PAIR, render, capture_replay=True)
    assert calls == PAIR
    sources = (await read_result(result["run_id"], "sources", verify_full=True))["rows"]
    assert sources[0]["replay"] == receipt and "replay" not in sources[1]


async def test_checkout_rechecks_idle_browser_and_close_is_final(launched):
    pool = batch_runtimes.BatchRuntimes()
    async with pool.lease("chromium") as first:
        pass
    first.connected = False
    async with pool.lease("chromium") as second:
        assert first.closed == 1 and second is not first
    await pool.close()
    await pool.close()
    with pytest.raises(RuntimeError, match="closed"):
        async with pool.lease("chromium"):
            pytest.fail("A closed pool opened another browser")
    assert not pool.idle and [runtime.closed for runtime in launched] == [1, 1]


async def test_cancellation_during_shutdown_waits_for_all_drivers(launched):
    pool = batch_runtimes.BatchRuntimes()
    async with pool.lease("chromium") as first, pool.lease("chromium"):
        pass
    started, release = asyncio.Event(), asyncio.Event()
    close = first.__aexit__

    async def blocked(*args):
        started.set()
        await release.wait()
        await close(*args)

    first.__aexit__ = blocked
    task = asyncio.create_task(pool.close())
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    assert [runtime.closed for runtime in launched] == [1, 1]


async def test_timeout_preserves_finished_results_and_releases_browsers(monkeypatch, launched):
    async def scrape(request, *, browser_factory, **kwargs):
        async with browser_factory("chromium"):
            if request.url == PAIR[1]:
                captcha._limits.get()[-1].timeout.reschedule(asyncio.get_running_loop().time())
                await asyncio.Future()
        return {"status": "ok", "stop": "selection_read"}

    monkeypatch.setattr(page_batch, "scrape_pages", scrape)
    result = await asyncio.wait_for(batch(PAIR), 3)
    sources = (await read_result(result["run_id"], "sources"))["rows"]
    assert [item["stop"] for item in sources] == ["selection_read", "batch_timeout"]
    assert [runtime.closed for runtime in launched] == [1]


async def test_driver_failure_does_not_strand_other_idle_runtime(launched):
    pool = batch_runtimes.BatchRuntimes()
    async with pool.lease("chromium") as first, pool.lease("chromium") as second:
        pass

    async def broken(*args):
        raise RuntimeError("driver shutdown failed")

    first.__aexit__ = broken
    with pytest.raises(RuntimeError, match="driver shutdown failed"):
        await pool.close()
    assert not pool.idle and second.closed == 1
