"""Offline compact MCP endurance test with a local origin and new temporary state."""

import argparse
import asyncio
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
from urllib.parse import parse_qs, urlsplit

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PAGES = 10
PAGE_SIZE = 500
TOTAL = PAGES * PAGE_SIZE


class Site(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.requests += 1
        parts = urlsplit(self.path)
        if parts.path == "/robots.txt":
            data = b"User-agent: *\nAllow: /\n"
            mime = "text/plain"
        elif parts.path == "/catalog":
            page = int(parse_qs(parts.query).get("page", ["1"])[0])
            if not 1 <= page <= PAGES:
                self.send_error(404)
                return
            start = (page - 1) * PAGE_SIZE
            content = "".join(
                f'<article data-id="{n}"><h2>Product {n}</h2><b>{n % 127}</b></article>'
                for n in range(start, start + PAGE_SIZE)
            )
            link = f'<a rel="next" href="?page={page + 1}">More</a>' if page < PAGES else ""
            data = f"<html><main>{content}</main>{link}</html>".encode()
            mime = "text/html"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("content-type", mime)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@asynccontextmanager
async def process(server, root):
    params = StdioServerParameters(
        command=str(server),
        args=["--compact"],
        cwd=root,
        env={"MAGIC_SCRAPER_DATA_DIR": str(root / "state"), "HOME": str(root), "USERPROFILE": str(root)},
    )
    with (root / "service.log").open("a") as log:
        async with (
            stdio_client(params, errlog=log) as (reader, writer),
            ClientSession(reader, writer) as client,
        ):
            await client.initialize()
            tools = {t.name: t.inputSchema["properties"] for t in (await client.list_tools()).tools}
            if not {"fast_css", "strict", "expected_total", "required_fields"} <= tools["scrape"].keys():
                raise RuntimeError("Outdated compact schema")

            async def call(tool, **kwargs):
                reply = await client.call_tool(tool, kwargs)
                if reply.isError or reply.structuredContent is None:
                    raise RuntimeError(f"{tool} failed")
                return reply.structuredContent

            yield call


def memory():
    try:
        import psutil
    except ImportError:
        return None
    return round(sum(child.memory_info().rss for child in psutil.Process().children()) / 2**20, 2)


async def verify(call, rid):
    offset = 0
    while offset < TOTAL:
        page = await call("read_result", run_id=rid, section="records", offset=offset, limit=100)
        rows = page["rows"]
        if not rows or page["total"] != TOTAL:
            raise ValueError("Missing rows")
        for n, row in enumerate(rows, offset):
            if row != {"id": str(n), "name": f"Product {n}", "value": str(n % 127)}:
                raise ValueError(f"Unexpected value at offset {n}")
        offset += len(rows)
        if page.get("next_offset", TOTAL) != offset:
            raise ValueError("Invalid result cursor")
    return offset


async def run(server, root, site, runs):
    url = f"http://127.0.0.1:{site.server_port}/catalog"
    samples = []
    start = time.perf_counter()
    previous = ""
    async with process(server, root) as call:
        for _ in range(runs):
            tick = time.perf_counter()
            result = await call(
                "scrape",
                url=url,
                render="off",
                max_pages=PAGES + 1,
                allow_private=True,
                row="article",
                fields={"id": "::attr(data-id)", "name": "h2", "value": "b"},
                fast_css=True,
                strict=True,
                key_field="id",
                required_fields=["name", "value"],
                expected_total=TOTAL,
                since_run=previous,
            )
            if (
                result["status"] != "ok"
                or result["strict"]["released_rows"] != TOTAL
                or result["coverage"]["unique_rows"] != TOTAL
                or result["pages"] != PAGES
            ):
                raise ValueError(f"Unexpected scrape status or coverage: {result.get('stop')}")
            if previous and result["delta"].get("unchanged") != TOTAL:
                raise ValueError("Spurious change or unavailable comparison")
            previous = result["run_id"]
            rows = await verify(call, previous)
            samples.append(
                dict(rows=rows, seconds=round(time.perf_counter() - tick, 3), child_rss_mib=memory())
            )
    if site.requests != runs * (PAGES + 1):
        raise ValueError("Unexpected number of requests")
    async with process(server, root) as call:
        replay = await verify(call, previous)
    if site.requests != runs * (PAGES + 1):
        raise ValueError("Replay contacted the origin")
    return dict(
        runs=runs,
        rows=runs * TOTAL,
        pages=PAGES * runs,
        requests=site.requests,
        rows_verified_after_restart=replay,
        seconds=round(time.perf_counter() - start, 3),
        samples=samples,
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--server", type=Path, default=Path(sys.executable).with_name("magic-scraper-mcp"))
    p.add_argument("--runs", type=int, default=12)
    args = p.parse_args()
    if args.runs < 2:
        p.error("--runs must be at least two")
    with TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), Site) as site:
        site.requests = 0
        Thread(target=site.serve_forever, daemon=True).start()
        try:
            print(json.dumps(asyncio.run(run(args.server.absolute(), Path(tmp), site, args.runs)), indent=2))
        finally:
            site.shutdown()
