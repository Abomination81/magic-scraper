"""Choose a browser by observed capabilities, preferring the installed Obscura."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import shutil
import socket
import tempfile
from pathlib import Path

import httpx

PROBE_HTML = """<html><body><div id="box" style="width:111px;height:25px">layout</div>
<div id="hidden" style="display:none">hidden</div>
<div id="scroll" style="height:20px;overflow:auto"><div style="height:200px">scroll</div></div>
<iframe srcdoc="<button>Frame</button>"></iframe></body></html>"""


def error_detail(exc: BaseException, limit: int = 180) -> str:
    """Timeouts and cancellations often have no message."""
    return next(iter(str(exc).splitlines()), type(exc).__name__)[:limit]


class BrowserRuntime:
    def __init__(self, mode="auto", *, headless=True, popups=False, downloads=False, streams=False):
        self.mode = mode
        self.headless = headless
        self.popups = popups
        self.downloads = downloads
        self.streams, self.stream_endpoint = streams, None
        self.selected = ""
        self.notes = []
        self.browser = None
        self.process = None
        self.playwright = None

    async def stop_obscura(self):
        if self.browser:
            try:
                await asyncio.wait_for(self.browser.close(), 2)
            except Exception:
                pass
            self.browser = None
        if self.process and self.process.returncode is None:
            with suppress(ProcessLookupError):
                self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), 2)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    self.process.kill()
                await self.process.wait()
        self.process = None

    async def obscura(self):
        binary = shutil.which("obscura") or str(Path.home() / ".local/bin/obscura")
        if not Path(binary).is_file():
            raise RuntimeError("Obscura executable unavailable")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        endpoint = f"http://127.0.0.1:{port}"
        # Only the local capability document is visited before the policy-controlled context.
        self.process = await asyncio.create_subprocess_exec(
            binary,
            "serve",
            "--port",
            str(port),
            "--host",
            "127.0.0.1",
            "--quiet",
            "--allow-private-network",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        async with httpx.AsyncClient(timeout=0.3) as client:
            for _ in range(30):
                if self.process.returncode is not None:
                    raise RuntimeError("Obscura server exited")
                try:
                    if (await client.get(endpoint + "/json/version")).is_success:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.1)
            else:
                raise RuntimeError("Obscura startup timed out")
        self.browser = await self.playwright.chromium.connect_over_cdp(endpoint, timeout=3000)
        context = await self.browser.new_context()
        try:
            intercepted = []

            async def handle(route):
                intercepted.append(route.request.url)
                await route.fulfill(status=200, content_type="text/html", body=PROBE_HTML)

            await context.route("**/*", handle)
            page = await context.new_page()
            await page.goto(endpoint + "/__magic_capability_probe", timeout=3000)
            measured = await page.evaluate("""() => ({
                layout: document.querySelector('#box').getBoundingClientRect().width === 111,
                hidden: document.querySelector('#hidden').getClientRects().length === 0,
                scroll: document.querySelector('#scroll').scrollHeight > document.querySelector('#scroll').clientHeight
            })""")
            measured["interception"] = bool(intercepted)
            measured["frames"] = len(page.frames) > 1
            self.notes.append({"engine": "obscura", "capabilities": measured})
            if not all(measured.values()):
                raise RuntimeError("Obscura lacks required UI exploration capabilities")
        finally:
            await context.close()
        self.selected = "obscura"

    async def probe_popups(self, engine):
        context = await self.browser.new_context()
        observed = []
        try:

            async def handle(route):
                observed.append(route.request.url)
                await route.fulfill(content_type="text/html", body="<button id=read>Show records</button>")

            await context.route("**/*", handle)
            page = await context.new_page()
            await page.goto("https://magic-capability.test/root", timeout=3000)
            await page.evaluate("window.magicOpenerValue='observed'")
            async with context.expect_page(timeout=3000) as opened:
                await page.evaluate("window.open('https://magic-capability.test/child','magic-child')")
            child = await opened.value
            await child.wait_for_load_state("domcontentloaded", timeout=3000)
            measured = dict(
                popups=child != page,
                popup_opener=await child.opener() == page,
                popup_initial_interception="https://magic-capability.test/child" in observed,
                popup_dom=await child.locator("#read").count() == 1,
                popup_opener_context=await child.evaluate("window.opener.magicOpenerValue") == "observed",
            )
            self.notes.append({"engine": engine, "capabilities": measured})
            if not all(measured.values()):
                raise RuntimeError("Browser lacks required popup exploration capabilities")
        finally:
            await context.unroute_all(behavior="ignoreErrors")
            await context.close()

    async def probe_downloads(self, engine):
        import base64
        from .browser_download_gate import DownloadGate

        context = await self.browser.new_context(accept_downloads=True)
        gate = None
        native_seen, denied = [], asyncio.Event()
        try:

            async def handle(route):
                if route.request.url.endswith("/native"):
                    native_seen.append("context")
                    await route.fulfill(content_type="application/octet-stream", body="magic-http-file")
                    return
                if route.request.url.endswith("/denied"):
                    await route.abort()
                    denied.set()
                    return
                await route.fulfill(
                    content_type="text/html",
                    body="""<button id=save onclick="const a=document.createElement('a');a.href=window.URL.createObjectURL(new Blob(['magic-file']));a.download='probe.txt';a.click()">Download</button>""",
                )

            async def native(route):
                if route.request.url.endswith("/native"):
                    native_seen.append("browser_fetch")
                    await route.session.send(
                        "Fetch.fulfillRequest",
                        {
                            "requestId": route.event["requestId"],
                            "responseCode": 200,
                            "responseHeaders": [
                                {"name": "Content-Type", "value": "application/octet-stream"}
                            ],
                            "body": base64.b64encode(b"magic-http-file").decode(),
                        },
                    )
                    route.done = True
                else:
                    await route.abort()
                    denied.set()

            gate = await DownloadGate(self.browser, native).start()
            await context.route("**/*", handle)
            page = await context.new_page()
            await page.goto("https://magic-capability.test/download", timeout=3000)
            async with page.expect_download(timeout=3000) as pending:
                await page.locator("#save").click(timeout=3000)
            download = await pending.value
            with tempfile.TemporaryDirectory(prefix="magic-download-probe-") as tmp:
                path = Path(tmp) / "payload"
                await asyncio.wait_for(download.save_as(path), 3)
                measured = {
                    "download_page": download.page == page,
                    "blob_download": download.url.startswith("blob:"),
                    "download_bytes": path.read_bytes() == b"magic-file",
                }
                await page.evaluate(
                    "document.body.innerHTML += '<a id=http href=/native download=probe.txt>HTTP</a><a id=denied href=/denied download=denied.txt>Denied</a>'"
                )
                async with page.expect_download(timeout=3000) as pending:
                    await page.locator("#http").click(timeout=3000)
                await asyncio.wait_for((await pending.value).save_as(path), 3)
                measured["native_download_interception"] = (
                    bool(native_seen) and path.read_bytes() == b"magic-http-file"
                )
                await page.locator("#denied").click(timeout=3000)
                await asyncio.wait_for(denied.wait(), 3)
                await gate.wait()
                measured["native_download_denial"] = denied.is_set()
            self.notes.append({"engine": engine, "capabilities": measured})
            if not all(measured.values()):
                raise RuntimeError("Browser lacks required download capture capabilities")
        finally:
            await context.unroute_all(behavior="ignoreErrors")
            await context.close()
            if gate:
                await gate.close()

    async def probe_socket_policy(self, engine):
        from .worker_policy import install, new_page

        context = await self.browser.new_context(service_workers="block")
        guard = None
        try:
            guard = await install(context, self.browser)
            denied, routed = asyncio.Event(), asyncio.Event()
            guard.notice = lambda url: denied.set()

            async def socket(route):
                routed.set()
                await route.close(code=1008, reason="capability probe")

            await context.route_web_socket("**/*", socket)
            page = await new_page(context)
            await page.evaluate("new WebSocket('ws://127.0.0.1:9/magic-policy-probe')")
            await asyncio.wait_for(routed.wait(), 2)
            await page.evaluate("""() => {
                window.workerRan = false;
                try {
                  const w = new Worker(URL.createObjectURL(new Blob(['postMessage("ran")'], {type:'text/javascript'})));
                  w.onmessage = () => window.workerRan = true;
                } catch (e) { if (e.name !== 'SecurityError') throw e; }
            }""")
            await asyncio.wait_for(denied.wait(), 2)
            measured = {
                "socket_interception": routed.is_set(),
                "worker_denied_before_execution": not await page.evaluate("window.workerRan"),
            }
            self.notes.append({"engine": engine, "capabilities": measured})
            if not all(measured.values()):
                raise RuntimeError("Browser cannot govern socket/worker traffic")
        finally:
            await context.close()
            if guard:
                await guard.close()

    async def __aenter__(self):
        from playwright.async_api import async_playwright

        self.playwright = await async_playwright().start()
        try:
            if not self.headless and self.mode == "obscura":
                raise ValueError("Headed session preparation requires Chromium")
            if self.mode in ("auto", "obscura") and self.headless:
                try:
                    async with asyncio.timeout(10):
                        await self.obscura()
                        await self.probe_socket_policy("obscura")
                        if self.popups:
                            await self.probe_popups("obscura")
                        if self.downloads:
                            await self.probe_downloads("obscura")
                        if self.streams:
                            await self.prepare_stream_endpoint()
                except Exception as exc:
                    self.notes.append(
                        {
                            "engine": "obscura",
                            "outcome": "unsupported_or_unavailable",
                            "reason": type(exc).__name__,
                            "detail": error_detail(exc),
                        }
                    )
                    await self.stop_obscura()
                    if self.mode == "obscura":
                        raise RuntimeError("Obscura did not pass the UI capability check") from exc
            if not self.browser:
                launch = {"headless": self.headless}
                if self.streams:
                    launch["args"] = [
                        "--remote-debugging-address=127.0.0.1",
                        "--remote-debugging-port=0",
                        "--enable-automation",
                    ]
                self.browser = await self.playwright.chromium.launch(**launch)
                self.selected = "chromium"
                await self.probe_socket_policy("chromium")
                if self.popups:
                    await self.probe_popups("chromium")
                if self.downloads:
                    await self.probe_downloads("chromium")
                if self.streams:
                    await self.prepare_stream_endpoint()
            return self
        except BaseException as exc:
            if self.selected:
                self.notes.append(
                    {
                        "engine": self.selected,
                        "outcome": "capability_or_startup_failed",
                        "reason": type(exc).__name__,
                        "detail": error_detail(exc),
                    }
                )
            await self.__aexit__(None, None, None)
            raise

    async def prepare_stream_endpoint(self):
        """Read the ephemeral endpoint from the launched browser's own profile."""
        import re

        session = await self.browser.new_browser_cdp_session()
        try:
            async with asyncio.timeout(3):
                args = (await session.send("Browser.getBrowserCommandLine"))["arguments"]
                profiles = [v.split("=", 1)[1] for v in args if v.startswith("--user-data-dir=")]
                if len(profiles) != 1:
                    raise ValueError("Isolated stream observer profile unavailable")
                path = Path(profiles[0]) / "DevToolsActivePort"
                if path.stat().st_size > 1024:
                    raise ValueError("Unexpected stream observer endpoint metadata")
                port, target = path.read_text().splitlines()
                if not port.isascii() or not port.isdigit() or not 0 < int(port) < 65536:
                    raise ValueError("Unexpected stream observer port")
                if not re.fullmatch(r"/devtools/browser/[A-Za-z0-9-]+", target):
                    raise ValueError("Unexpected stream observer target")
                self.stream_endpoint = f"ws://127.0.0.1:{port}{target}"
        finally:
            await session.detach()

    async def __aexit__(self, *_):
        try:
            await self.stop_obscura()
        finally:
            if self.playwright:
                await self.playwright.stop()
                self.playwright = None
