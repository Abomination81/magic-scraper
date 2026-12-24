"""2Captcha first, then a person, against a loopback site. No outside requests."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import httpx
import pytest

from abom81 import solvers
from magic_scraper import captcha, page_scrape
from magic_scraper import keychain_results as store
from magic_scraper.captcha_tool import CaptchaRequest, solve_captcha
from magic_scraper.models import DiscoveryRequest

SITEKEY = "6L" + "a" * 38
GATE = f"""<html><title>Verify you are human</title><form method="post" action="/verify">
<div class="g-recaptcha" data-sitekey="{SITEKEY}"></div>
<textarea name="g-recaptcha-response"></textarea></form></html>"""
ITEMS = "<html><title>Items</title><table><tr><th>name</th></tr><tr><td>Lamp</td></tr></table></html>"
BLANK = """<html><head><meta name="robots" content="noindex,nofollow">
<script>document.cookie = 'seen=1; path=/'; location.reload()</script></head><body></body></html>"""
APP = "document.querySelector('#app').innerHTML = '<table><tr><th>name</th></tr><tr><td>Desk</td></tr></table>'"
CONTACT = f"""<html><title>Contact us</title><div class="g-recaptcha" data-sitekey="{SITEKEY}"
data-callback="done"></div><script>function done(t) {{ document.title = 'got ' + t; }}</script></html>"""


@pytest.fixture
def site():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, body="", **headers):
            self.send_response(status)
            for name, value in {"Content-Type": "text/html", **headers}.items():
                self.send_header(name.replace("_", "-"), value)
            self.end_headers()
            self.wfile.write(body.encode())

        def do_GET(self):
            if self.path == "/robots.txt":
                return self.reply(404)
            if self.path in ("/blocked", "/checked") and "pass=yes" not in self.headers.get("Cookie", ""):
                page = GATE.replace("6L", "") if self.path == "/checked" else GATE
                if self.path == "/checked":
                    page = page.replace(' class="g-recaptcha" data-sitekey="' + SITEKEY[2:] + '"', "")
                return self.reply(403, page, cf_mitigated="challenge")
            if self.path == "/blank":
                if "seen=1" in self.headers.get("Cookie", ""):
                    return self.reply(200, "<div id=app></div><script src=/app.js></script>")
                return self.reply(200, BLANK)
            if self.path == "/app.js":
                return self.reply(200, APP, Content_Type="text/javascript")
            if self.path == "/contact":
                return self.reply(200, CONTACT)
            self.reply(200, ITEMS if "pass=yes" in self.headers.get("Cookie", "") else GATE)

        def do_POST(self):
            form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
            good = form.get("g-recaptcha-response") == ["good"]
            self.reply(303, Location="/items", **({"Set_Cookie": "pass=yes; Path=/"} if good else {}))

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture(autouse=True)
def setup(tmp_path, monkeypatch):
    pytest.importorskip("playwright.async_api")
    monkeypatch.setattr(store, "ROOT", tmp_path / "runs")
    monkeypatch.setattr(captcha, "_POLL_SECONDS", 0.1)
    monkeypatch.setattr(captcha, "_CLEAR_SECONDS", 1.5)
    monkeypatch.setenv("ABOM81_CAPTCHA_HUMAN_SECONDS", "5")
    monkeypatch.setenv("ABOM81_2CAPTCHA_KEY", "test-key")


@pytest.fixture
def twocaptcha(monkeypatch):
    calls = []

    def answer(result):
        def solve(kind, url, sitekey, **extra):
            calls.append((kind, sitekey))
            return result

        monkeypatch.setattr(solvers, "solve_twocaptcha", solve)
        return calls

    return answer


@pytest.fixture
def person(monkeypatch):
    """Runs the visible window headless, and optionally types a token into it."""
    windows, real = [], captcha._open_page

    def sits_down(token=""):
        def open_page(source, url, *, headless):
            opened = real(source, url, headless=True)
            if headless:
                return opened
            windows.append(url)

            class Window:
                async def __aenter__(self):
                    page = await opened.__aenter__()
                    if token:
                        await captcha._deliver(page, "recaptcha", token, submit=True)
                    return page

                async def __aexit__(self, *exc):
                    return await opened.__aexit__(*exc)

            return Window()

        monkeypatch.setattr(captcha, "_open_page", open_page)
        return windows

    return sits_down


def solve(site, path="/items", **options):
    return solve_captcha(
        CaptchaRequest(url=site + path, browser="chromium", allow_private=True, delay=0, **options)
    )


async def test_twocaptcha_clears_the_page_without_a_person(site, twocaptcha, person):
    calls, windows = twocaptcha({"ok": True, "token": "good"}), person("good")
    result = await solve(site)
    assert result["solve_note"] == "captcha_recaptcha:2captcha"
    assert result["solved"] and result["title"] == "Items" and result["page_state"] == "accessible"
    assert calls == [("recaptcha", SITEKEY)] and not windows


@pytest.mark.parametrize(
    "reply,reason",
    [
        ({"ok": False, "error": {"kind": "blocked", "error_code": "ERROR_ZERO_BALANCE"}}, "error_zero_balance"),
        ({"ok": False, "error": {"kind": "timeout"}}, "timeout"),
        ({"ok": True, "token": "bad"}, "token_rejected"),
    ],
)
async def test_person_takes_over_when_twocaptcha_fails(site, twocaptcha, person, reply, reason):
    twocaptcha(reply)
    windows = person("good")
    result = await solve(site)
    assert result["solve_note"] == f"captcha_recaptcha:2captcha={reason}:human"
    assert result["solved"] and result["title"] == "Items" and len(windows) == 1


async def test_without_a_key_the_person_is_asked_directly(site, twocaptcha, person, monkeypatch):
    monkeypatch.setattr(solvers.settings, "solvers", {})
    monkeypatch.delenv("ABOM81_2CAPTCHA_KEY")
    calls = twocaptcha({"ok": True, "token": "good"})
    person("good")
    assert (await solve(site))["solve_note"] == "captcha_recaptcha:2captcha=no_key:human"
    assert not calls


async def test_both_failing_is_reported_as_unsolved(site, twocaptcha, person, monkeypatch):
    twocaptcha({"ok": True, "token": "bad"})
    person()
    monkeypatch.setenv("ABOM81_CAPTCHA_HUMAN_SECONDS", "1")
    result = await solve(site)
    assert result["solve_note"] == "captcha_recaptcha:2captcha=token_rejected:human=timeout"
    assert not result["solved"] and result["page_state"] == "challenge"


async def test_zero_seconds_turns_the_window_off(site, twocaptcha, person, monkeypatch):
    twocaptcha({"ok": False, "error": {"kind": "timeout"}})
    windows = person("good")
    monkeypatch.setenv("ABOM81_CAPTCHA_HUMAN_SECONDS", "0")
    assert (await solve(site))["solve_note"].endswith(":human=off")
    assert not windows


async def test_embedded_widget_gets_the_token_and_its_callback(site, twocaptcha, person):
    twocaptcha({"ok": True, "token": "good"})
    result = await solve(site, "/contact")
    assert result["solve_note"] == "captcha_recaptcha:2captcha" and result["title"] == "got good"


async def test_scrape_reads_records_after_the_solve(site, twocaptcha, person):
    twocaptcha({"ok": True, "token": "bad"})
    person("good")
    request = DiscoveryRequest(url=site + "/items", browser="chromium", allow_private=True, delay=0, max_pages=1)
    result = await page_scrape.scrape_pages(request, force_render=True)
    assert "captcha_recaptcha:2captcha=token_rejected:human" in json.dumps(result)
    assert result["pages"] == 1 and "Lamp" in json.dumps(result)


async def test_the_clock_stops_for_solving_and_then_resumes():
    async with captcha.time_limit(0.2):
        with captcha._paused_limits():
            await asyncio.sleep(0.4)
    with pytest.raises(TimeoutError):
        async with captcha.time_limit(0.2):
            with captcha._paused_limits():
                await asyncio.sleep(0.3)
            await asyncio.sleep(0.4)


def test_twocaptcha_api_keeps_the_key_out_of_urls(monkeypatch):
    seen, client = [], httpx.Client
    replies = iter(
        [
            {"errorId": 0, "taskId": 7},
            {"errorId": 0, "status": "processing"},
            {"errorId": 0, "status": "ready", "cost": "0.00299", "solution": {"token": "tok"}},
        ]
    )

    def handler(request):
        assert "test-key" not in str(request.url)
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json=next(replies))

    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(solvers.time, "sleep", lambda seconds: None)
    result = solvers.solve_twocaptcha("turnstile", "https://shop.test/", "0x4AAA")
    assert result == {"ok": True, "provider": "twocaptcha", "token": "tok"}
    assert [path for path, _ in seen] == ["/createTask", "/getTaskResult", "/getTaskResult"]
    assert seen[0][1] == {
        "clientKey": "test-key",
        "task": {
            "type": "TurnstileTaskProxyless",
            "websiteURL": "https://shop.test/",
            "websiteKey": "0x4AAA",
        },
    }


def test_key_comes_from_the_keychain_item_named_in_config(monkeypatch):
    from abom81 import openai_provider, twocaptcha

    monkeypatch.delenv("ABOM81_2CAPTCHA_KEY")
    monkeypatch.setattr(solvers.settings, "solvers", {"twocaptcha_secret_id": "sb_test"})
    monkeypatch.setattr(openai_provider, "_keychain_secret", {"sb_test": "from-keychain"}.get)
    assert twocaptcha.key() == solvers.twocaptcha_key() == "from-keychain"
    assert solvers.available()["twocaptcha"]
    monkeypatch.setattr(openai_provider, "_keychain_secret", lambda secret_id: None)
    assert not solvers.available()["twocaptcha"]


@pytest.mark.parametrize(
    "path,note", [("/blocked", "captcha_recaptcha:2captcha"), ("/checked", "captcha_check:2captcha=unsupported:human")]
)
async def test_forced_render_solves_a_403_check(site, twocaptcha, person, path, note):
    twocaptcha({"ok": True, "token": "good"})
    person("good")
    request = DiscoveryRequest(url=site + path, browser="chromium", allow_private=True, delay=0, max_pages=1)
    result = await page_scrape.scrape_pages(request, force_render=True)
    assert note in json.dumps(result), result
    assert result["pages"] == 1 and "Lamp" in json.dumps(result)


@pytest.mark.parametrize("seconds", ["5", "0"])
async def test_blank_page_that_reloads_itself_is_a_check(site, twocaptcha, person, monkeypatch, seconds):
    monkeypatch.setenv("ABOM81_CAPTCHA_HUMAN_SECONDS", seconds)
    windows = person()
    request = DiscoveryRequest(url=site + "/blank", browser="chromium", allow_private=True, delay=0, max_pages=1)
    result = await page_scrape.scrape_pages(request, force_render=True)
    if seconds == "0":
        assert result["stop"] == "challenge" and result["pages"] == 0 and not windows
        assert result["errors"][0]["captcha"] == "captcha_check:2captcha=unsupported:human=off"
    else:
        assert "captcha_check:2captcha=unsupported:human" in json.dumps(result) and len(windows) == 1
        assert result["pages"] == 1 and "Desk" in json.dumps(result)
