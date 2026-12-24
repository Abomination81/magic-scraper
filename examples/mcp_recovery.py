"""Exercise MCP recovery against two local sites using a temporary profile."""

import asyncio
from contextlib import asynccontextmanager
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from collections import Counter
import threading
from uuid import uuid4


@asynccontextmanager
async def session(state):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "magic_scraper.mcp", "--compact"],
        env={"MAGIC_SCRAPER_DATA_DIR": str(Path(state).resolve()), "ABOM81_CAPTCHA_HUMAN_SECONDS": "0"},
    )
    async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
        await client.initialize()

        async def call(tool, **kwargs):
            reply = await client.call_tool(tool, kwargs)
            if reply.isError:
                raise RuntimeError(f"{tool} failed")
            return reply.structuredContent

        yield call


async def read(call, run_id, section="records"):
    return (await call("read_result", run_id=run_id, section=section))["rows"]


hits = Counter()
profile = "localtest-" + uuid4().hex


class Site(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        key = self.path
        hits[key] += 1
        code = 200
        if self.path == "/robots.txt":
            body = "User-agent: *\nDisallow: /restricted"
        elif self.path == "/page1":
            body = '<html><h1>Page one</h1><a rel="next" href="/page2">Next</a></html>'
        elif self.path == "/verified":
            body = '<html><h1 id="ready">Test session</h1></html>'
        elif self.path in (
            "/verify",
            "/deferred",
            "/page2",
        ) and "fixture_verified=yes" not in self.headers.get("Cookie", ""):
            body = (
                "<html><head><title>Just a moment...</title></head><body>Verify you are human</body></html>"
            )
            code = 403
        else:
            body = f"<html><h1>Result {self.path}</h1></html>"
        self.send_response(code)
        if self.path == "/verified":
            self.send_header("Set-Cookie", "fixture_verified=yes; Path=/; SameSite=Lax; HttpOnly")
        self.send_header("Content-Type", "text/plain" if key == "/robots.txt" else "text/html")
        self.end_headers()
        self.wfile.write(body.encode())


async def exercise(state):

    servers = [ThreadingHTTPServer(("127.0.0.1", 0), Site) for _ in range(2)]
    for s in servers:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    first, second = ["http://127.0.0.1:" + str(s.server_port) for s in servers]
    try:
        async with session(state) as call:
            opts = dict(allow_private=True, fields={"title": "h1"})
            interrupt = await call("scrape", url=first + "/page1", max_pages=2, **opts)
            assert interrupt["stop"] == "challenge" and interrupt["coverage"]["more_pages"]
            assert interrupt["continuation"]["url"] == first + "/page2"
            assert len(await read(call, interrupt["run_id"])) == 1
            b = await call(
                "scrape_batch",
                urls=[
                    first + "/verify",
                    first + "/deferred",
                    second + "/allowed",
                    second + "/restricted",
                    second + "/next",
                ],
                **opts,
            )
            sources = await read(call, b["run_id"], "sources")
            pending = await read(call, b["run_id"], "pending")
            records = await read(call, b["run_id"])
            print(
                "stops",
                [x["stop"] for x in sources],
                "pending",
                len(pending),
                "returned",
                len(records),
                "recovery",
                sources[0].get("recovery"),
            )
            assert (
                sources[1]["deferred"]
                and not hits["/deferred"]
                and len(records) == 2
                and len(pending) == 2
                and not hits["/restricted"]
            )
            assert sources[0]["recovery"]["action"] == "interactive_verification"
            assert b["pending_hosts"] == {first.split("//")[1]: 2}
            disc = await call("find_tools", query="captcha")
            assert disc["matches"][0]["name"] == "prepare_access_profile"
            recipe = dict(
                url=first + "/verified",
                ready_selector="#ready",
                allow_private=True,
                access_profile=profile,
                max_seconds=15,
                lifetime_seconds=90,
            )
            response = await call("run_tool", name="prepare_access_profile", arguments={"request": recipe})
            assert response.get("status") == "prepared"
            assert (
                await call("scrape_batch", retry_from=b["run_id"], retry_host=second.split("//")[1], **opts)
            )["status"] == "no_match"
            b2 = await call(
                "scrape_batch",
                retry_from=b["run_id"],
                retry_host=first.split("//")[1],
                access_profile=profile,
                **opts,
            )
            resumed = await call("scrape", **interrupt["continuation"], access_profile=profile, **opts)
            assert resumed["status"] == "ok" and hits["/page1"] == 1 and hits["/page2"] == 2
            records2 = await read(call, b2["run_id"])
            print("after fixture verification", len(records2), "returned", dict(hits))
            assert b2["status"] == "ok" and len(records2) == 2 and hits["/next"] == hits["/allowed"] == 1
            assert hits["/verify"] == 2 and hits["/deferred"] == 1 and not hits["/restricted"]
    finally:
        for s in servers:
            s.shutdown()
            s.server_close()


if __name__ == "__main__":
    with TemporaryDirectory() as state:
        asyncio.run(exercise(state))
