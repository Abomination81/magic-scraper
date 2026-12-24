"""Offline HTTP refresh, including the complete compact pagination/extraction path."""

import asyncio
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from threading import Thread
from unittest.mock import Mock

import httpx
import pytest

from magic_scraper import keychain_results as store, page_refresh
from magic_scraper.models import DiscoveryRequest
from magic_scraper.page_scrape import scrape_pages
from magic_scraper.transport import Transport

URL = "https://example.test/items"
DATE = "Wed, 21 Oct 2015 07:28:00 GMT"
ETAG = '"version-1"'


@pytest.fixture(autouse=True)
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "ROOT", tmp_path / "keychain")
    return tmp_path / "page-refresh-v1"


@asynccontextmanager
async def transport(handler, *, enabled=True, policy=None, profile=None, **options):
    request = DiscoveryRequest(url=URL, allow_private=True, delay=0, **(policy or {}))
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), trust_env=False, **options
    ) as client:
        t = Transport(request, client=client, profile=profile)
        if enabled:
            t.enable_revalidation()
        try:
            yield t
        finally:
            await t.close()


def document(body="public", **headers):
    return httpx.Response(200, text=body, headers={"etag": ETAG, **headers})


async def test_ten_page_recrawl_transfers_only_the_changed_document():
    versions = [1] * 10
    exchanges = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            number = int(self.path.removeprefix("/items?page="))
            version = versions[number - 1]
            tag = f'"{number}-{version}"'
            next_link = f'<a rel="next" href="?page={number + 1}">Next</a>' if number < 10 else ""
            body = f"<html><main><b>{number}</b><i>{version}</i></main>{next_link}</html>".encode()
            supplied = self.headers.get("If-None-Match")
            status = 304 if supplied == tag else 200
            if status == 304:
                body = b""
            exchanges.append((number, supplied, status, len(body), self.headers.get("Cache-Control")))
            self.send_response(status)
            self.send_header("ETag", tag)
            if body:
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            if body:
                self.wfile.write(body)

        def log_message(self, *args):
            pass

    async def crawl(enabled):
        exchanges.clear()
        policy = DiscoveryRequest(
            url=f"http://127.0.0.1:{server.server_port}/items?page=1",
            allow_private=True,
            delay=0,
            max_pages=10,
            max_requests=10,
            respect_robots=False,
        )
        async with httpx.AsyncClient(trust_env=False) as client:
            t = Transport(policy, client=client)
            report = await scrape_pages(
                policy,
                transport=t,
                revalidate=enabled,
                use_memory=False,
                row="main",
                fields={"id": "b", "version": "i"},
            )
        assert report.get("revalidation", {"enabled": False}) == t.revalidation_stats()
        assert report["status"] == "ok", report
        assert report["pages"] == report["requests"] == len(exchanges) == 10
        assert report["bytes"] == sum(x[3] for x in exchanges)
        contents = {
            key: store.read_saved(report["run_id"], key, verify_full=True)["sha256"]
            for key in report["sections"]
        }
        records = store.read_saved(report["run_id"], "records")["rows"]
        assert records == [{"id": str(i), "version": str(v)} for i, v in enumerate(versions, 1)]
        return contents, t.revalidation_stats(), report["bytes"]

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            first, stats, original_size = await crawl(True)
            assert stats["stored"] == 10 and all(x[1] is None for x in exchanges)
            versions[5] = 2
            refreshed, stats, transferred = await crawl(True)
            assert all(x[1] == f'"{x[0]}-1"' and x[4] == "no-cache" for x in exchanges)
            assert [x[0] for x in exchanges if x[2:4] == (304, 0)] == [1, 2, 3, 4, 5, 7, 8, 9, 10]
            assert exchanges[5][2:4] == (200, transferred)
            assert 0 < transferred < original_size
            assert stats == dict(
                enabled=True,
                conditional_requests=10,
                not_modified=9,
                reused_bytes=original_size - transferred,
                stored=1,
                errors=0,
            )
            fresh, stats, _ = await crawl(False)
            assert stats == {"enabled": False}
            assert all(x[1] is None and x[2] == 200 for x in exchanges)
            assert refreshed == fresh != first
        finally:
            server.shutdown()
            thread.join()


async def test_last_modified_decoding_pagination_and_budget():
    sent = []
    body = b"caf\xe9" * 256

    def handler(request):
        sent.append(request.headers)
        if len(sent) > 1:
            return httpx.Response(304)
        return httpx.Response(
            200,
            content=body,
            headers={
                "content-type": "text/plain; charset=iso-8859-1",
                "last-modified": DATE,
                "link": '<?page=2>; rel="next"',
                "cache-control": "no-cache",
            },
        )

    async with transport(handler, policy={"max_total_bytes": 2048}) as t:
        original = await t.get(URL)
        t.enable_revalidation()
        again = await t.request("GET", URL, retain_bytes=True, refresh=False)
        assert again.body == original.body == "café" * 256
        assert not original.body_bytes and again.body_bytes == body
        assert again.model_dump() == original.model_dump()
        assert sent[1]["if-modified-since"] == DATE and "if-none-match" not in sent[1]
        assert (await t.get(URL)).state == "budget_exhausted"
        assert t.requests == 2 and t.bytes == 1024 and t.revalidation_stats()["reused_bytes"] == 1024


async def test_variant_identity_and_etag_precedence():
    sent = []

    def handler(request):
        sent.append(request.headers.get("if-none-match"))
        assert "if-modified-since" not in request.headers
        lang = request.headers.get("accept-language", "en")
        if sent[-1]:
            return httpx.Response(304)
        return document(
            lang, etag=f'W/"{lang}"', vary="Accept-Language, Accept-Encoding", **{"last-modified": DATE}
        )

    async with transport(handler) as t:
        assert (await t.get(URL)).body == "en"
        t.client.headers["Accept-Language"] = "fr"
        assert (await t.get(URL)).body == "fr"
        assert (await t.get(URL + "?page=2")).body == "fr"
        assert (await t.get(URL)).body == "fr"
        del t.client.headers["Accept-Language"]
        assert (await t.get(URL)).body == "en"
    assert sent == [None, None, None, 'W/"fr"', 'W/"en"']


@pytest.mark.parametrize(
    "headers",
    [
        {"cache-control": "public, No-Store"},
        {"cache-control": 'Private="X-User"'},
        {"set-cookie": "session=abc; Path=/"},
        {"vary": "Accept-Encoding, Cookie"},
        {"vary": "Authorization"},
        {"vary": "*"},
        {"vary": "X-Tenant"},
        {"content-type": "application/octet-stream"},
        {"content-range": "bytes 0-3/99"},
        {"content-disposition": "attachment"},
        {"etag": "*"},
        {"etag": '"a", "b"'},
        {"link": '</items?token=abc>; rel="next"'},
    ],
)
async def test_unstorable_responses_never_seed_conditionals(headers, root):
    def handler(request):
        assert "if-none-match" not in request.headers
        return document(**headers)

    for _ in range(2):
        async with transport(handler) as t:
            assert (await t.get(URL)).body == "public"
            assert t.revalidation_stats()["stored"] == 0
    assert not root.exists()


@pytest.mark.parametrize(
    "options",
    [
        {"headers": {"Authorization": "Bearer a"}},
        {"headers": {"X-Api-Key": "a"}},
        {"headers": {"Range": "bytes=0-200"}},
        {"headers": {"Cache-Control": "no-store"}},
        {"auth": ("user", "pass")},
        {"cookies": {"session": "a"}},
        {"params": {"token": "a"}},
        {"policy": {"browser": "auto"}},
    ],
)
async def test_excluded_clients_cannot_read_or_replace_public_entry(options):
    async with transport(lambda _: document()) as t:
        await t.get(URL)

    def handler(request):
        assert "if-none-match" not in request.headers
        return document("other", etag='"other"')

    async with transport(handler, **options) as t:
        assert (await t.get(URL)).body == "other"
        assert t.revalidation_stats()["stored"] == 0
    async with transport(lambda _: httpx.Response(304)) as t:
        assert (await t.get(URL)).body == "public"


async def test_session_and_request_exclusions(root):
    def handler(request):
        assert "if-none-match" not in request.headers and "cache-control" not in request.headers
        return document("only for this request")

    async with transport(handler) as t:
        for suffix in (
            "?access_token=abc",
            "?%73ig=abc",
            "?code=abc",
            "#token=abc",
            "/secret/abc",
            "/session/abc",
            "?page=1%26token%3Dabc",
        ):
            await t.get(URL + suffix)
        await t.request("POST", URL, read_only=True)
        await t.request("GET", URL, hx_request=True)
        await t.get("https://example.test/robots.txt")
        t.client.cookies.set("sid", "abc")
        await t.get(URL)
    profile = Mock(data={}, operation_key=Mock(return_value=""), http_headers=Mock(return_value={}))
    async with transport(handler, profile=profile) as t:
        await t.get(URL)
    assert not root.exists()


@pytest.mark.parametrize("enabled", [False, True])
async def test_document_client_does_not_share_either_cache(enabled):
    def handler(request):
        assert "if-none-match" not in request.headers and "cache-control" not in request.headers
        return document("isolated", etag='"isolated"')

    def normal(request):
        return httpx.Response(304) if "if-none-match" in request.headers else document()

    async with transport(normal, enabled=enabled) as t:
        assert (await t.get(URL)).body == "public"
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            other = await t.request("GET", URL, document_client=client, refresh=False, follow_redirects=False)
            assert other.body == "isolated"
        assert (await t.get(URL)).body == "public"
        assert t.requests == (3 if enabled else 2)
        if enabled:
            assert t.revalidation_stats()["not_modified"] == 1


@pytest.mark.parametrize(
    "headers",
    [
        {"cache-control": "no-store"},
        {"vary": "Cookie"},
        {"set-cookie": "sid=x"},
        {"etag": '"different"'},
        {"content-type": "application/json"},
    ],
)
async def test_invalid_304_fails_closed_and_revokes_snapshot(headers, root):
    async with transport(lambda _: document()) as t:
        await t.get(URL)
    async with transport(lambda _: httpx.Response(304, headers=headers)) as t:
        failed = await t.request("GET", URL, retain_bytes=True)
        assert failed.state == "invalid_revalidation" and not failed.body and not failed.body_bytes
        assert not t.revalidation_stats()["not_modified"]
    assert not list(root.glob("*.page"))
    async with transport(lambda _: httpx.Response(304)) as t:
        assert (await t.get(URL)).state == "invalid_revalidation"


@pytest.mark.parametrize(
    ("failure", "state"), [(503, "server_error"), (404, "not_found"), (None, "network_error")]
)
async def test_failure_never_returns_previous_body(failure, state):
    def handler(request):
        if "if-none-match" not in request.headers:
            return document()
        if failure is None:
            raise httpx.ReadTimeout("unavailable")
        return httpx.Response(failure)

    async with transport(handler) as t:
        assert (await t.get(URL)).body == "public"
        result = await t.request("GET", URL, retry_attempts=1)
        assert result.state == state and not result.body
        assert t.revalidation_stats()["not_modified"] == 0


async def test_checksum_binds_metadata_body_and_request_identity(root):
    seen = []

    def handler(request):
        seen.append(request.headers.get("if-none-match"))
        return document(request.url.path)

    async with transport(handler) as t:
        await t.get(URL)
        (path,) = root.glob("*.page")
        if os.name == "posix":
            assert root.stat().st_mode & 0o077 == path.stat().st_mode & 0o077 == 0
        payload = path.read_bytes()
        assert URL.encode() not in payload
        for corrupted in (payload[:-1] + b"!", payload.replace(b"version-1", b"version-2"), b"incomplete"):
            path.write_bytes(corrupted)
            assert (await t.get(URL)).body == "/items"
            assert path.read_bytes() == payload
        await t.get(URL + "/other")
        (other,) = set(root.glob("*.page")) - {path}
        path.write_bytes(other.read_bytes())
        assert (await t.get(URL)).body == "/items"
    assert seen == [None] * 6


async def test_unsafe_storage_does_not_follow_links_or_break_fetch(root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    root.symlink_to(outside, target_is_directory=True)
    async with transport(lambda _: document()) as t:
        assert (await t.get(URL)).body == "public"
        assert not list(outside.iterdir())
        root.unlink()
        await t.get(URL)
        (path,) = root.glob("*.page")
        target = outside / "target"
        path.rename(target)
        path.symlink_to(target)
        assert (await t.get(URL)).body == "public"
        assert path.is_symlink() and t.revalidation_stats()["conditional_requests"] == 0
        assert t.revalidation_stats()["errors"] == 2


async def test_atomic_write_failure_keeps_old_snapshot_but_returns_live_response(root, monkeypatch):
    async with transport(lambda _: document()) as t:
        await t.get(URL)
    (path,) = root.glob("*.page")
    original = path.read_bytes()

    def full(*args):
        raise OSError("disk full")

    monkeypatch.setattr(page_refresh.os, "replace", full)
    async with transport(lambda _: document("new", etag='"new"')) as t:
        assert (await t.get(URL)).body == "new"
        assert t.revalidation_stats()["errors"] == 1
        assert path.read_bytes() == original and not (root / ".pending").exists()


async def test_concurrent_writes_respect_entry_and_size_limits(root, monkeypatch):
    monkeypatch.setattr(page_refresh, "MAX_ENTRIES", 4)
    monkeypatch.setattr(page_refresh, "MAX_BYTES", 700)

    async def write(number, size):
        async with transport(lambda _: document("x" * size)) as t:
            assert (await t.get(URL + f"?page={number}")).size == size
            assert t.revalidation_stats()["stored"] == 1

    await asyncio.gather(*(write(n, 10) for n in range(7)))
    assert len(list(root.glob("*.page"))) == 4
    await asyncio.gather(*(write(n, 200) for n in range(7, 14)))
    files = list(root.glob("*.page"))
    assert 0 < len(files) < 4 and sum(p.stat().st_size for p in files) <= 700


async def test_late_writer_cannot_overwrite_newer_validator_or_body():
    async with transport(lambda _: document()) as t:
        await t.get(URL)
    started, resume = asyncio.Event(), asyncio.Event()

    async def slow(request):
        assert request.headers["if-none-match"] == ETAG
        started.set()
        await resume.wait()
        return document("older", etag='"older"')

    async with transport(slow) as a, transport(lambda _: document("new", etag='"new"')) as b:
        async with asyncio.timeout(3):
            pending = asyncio.create_task(a.get(URL))
            await started.wait()
            assert (await b.get(URL)).body == "new"
            resume.set()
            assert (await pending).body == "older"

    def verify(request):
        assert request.headers["if-none-match"] == '"new"'
        return httpx.Response(304)

    async with transport(verify) as t:
        assert (await t.get(URL)).body == "new"


async def test_smaller_budget_truncation_and_replacement_without_validator(root):
    async with transport(lambda _: document("a" * 1025)) as t:
        await t.get(URL)
    async with transport(lambda _: document("a" * 1025), policy={"max_response_bytes": 1024}) as t:
        assert (await t.get(URL)).state == "truncated"
        assert not t.revalidation_stats()["conditional_requests"]
        assert not t.revalidation_stats()["stored"]
    async with transport(lambda _: document()) as t:
        await t.get(URL)
    async with transport(lambda _: httpx.Response(200, text="no validator")) as t:
        assert (await t.get(URL)).body == "no validator"
        assert t.revalidation_stats()["conditional_requests"] == 1
    assert not list(root.glob("*.page"))


async def test_redirect_hops_never_forward_origin_validators():
    async with transport(lambda _: document()) as t:
        await t.get(URL)

    def handler(request):
        if request.url.path == "/items":
            assert request.headers["if-none-match"] == ETAG
            return httpx.Response(302, headers={"location": "/new"})
        assert "if-none-match" not in request.headers
        return document("new")

    async with transport(handler) as t:
        result = await t.get(URL)
        assert result.redirects == [URL] and result.body == "new"
        assert t.requests == 2


async def test_changed_request_headers_and_client_hooks_do_not_seed_public_storage(root):
    async def add_session(request):
        request.headers["X-Session"] = "per-request"

    async with transport(lambda _: document(), event_hooks={"request": [add_session]}) as t:
        await t.get(URL)

    def changed(request):
        request.headers["Accept-Language"] = "de"
        return document("other variant")

    async with transport(changed) as t:
        assert (await t.get(URL)).body == "other variant"
    assert not root.exists()


async def test_while_streaming_reuse_still_counts_against_total_budget():
    async with transport(lambda _: document("x" * 600)) as t:
        await t.get(URL)
    started, resume = asyncio.Event(), asyncio.Event()

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"a" * 300
            started.set()
            await resume.wait()
            yield b"b" * 300

    def handler(request):
        if request.url.path == "/items":
            return httpx.Response(304)
        return httpx.Response(200, stream=Stream(), headers={"content-type": "text/plain", "etag": ETAG})

    async with transport(handler, policy={"max_total_bytes": 1024}) as t:
        async with asyncio.timeout(3):
            pending = asyncio.create_task(t.get(URL + "/other"))
            await started.wait()
            assert (await t.get(URL)).size == 600
            resume.set()
            remaining = await pending
        assert remaining.truncated and remaining.size == t.bytes == 424
        assert (await t.get(URL)).state == "budget_exhausted"
