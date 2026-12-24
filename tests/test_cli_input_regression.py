"""Offline checks at the scrape/read command boundary."""

import json
import sys
from unittest.mock import AsyncMock

import httpx
import pytest

from magic_scraper import cli, keychain, keychain_results as store
from magic_scraper.page_scrape import scrape_pages
from magic_scraper.transport import Transport

URL = "https://shop.test/old/blue-lamp/AB123"
MOVED = "https://shop.test/new/blue-lamp/AB123"
OFFER = """<script type="application/ld+json">{"@type":"Product","sku":"0012","name":"Lamp",
"offers":{"price":"9.00","priceCurrency":"USD","availability":"InStock"}}</script>"""


@pytest.fixture
def command(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(store, "ROOT", tmp_path / "saved")
    monkeypatch.setattr(keychain, "scrape_pages", AsyncMock(side_effect=AssertionError("unexpected fetch")))

    def invoke(*args, code=0, error=None):
        monkeypatch.setattr(sys, "argv", ["magic-scraper", *map(str, args)])
        with pytest.raises(SystemExit) as exit_info:
            cli.main()
        output = capsys.readouterr()
        assert exit_info.value.code == code, output.err[:500]
        if error:
            assert not output.out
            assert error in output.err and "Traceback" not in output.err
            assert len(output.err) < 4096
            return
        assert not output.err
        return json.loads(output.out)

    return invoke


@pytest.mark.parametrize(
    ("url", "options", "message"),
    [
        ("https://1.2.3.500/", [], "URL"),
        ("https://shop.test/\x7f", [], "URL"),
        ("https://bad host.test/", [], "URL"),
        ("https://shop.test:0/", [], "URL"),
        (URL, ["--allow-host", "shop.test:not-a-port"], "--allow-host"),
        (URL, ["--allow-host", "cdn.test:70000"], "--allow-host"),
        (URL, ["--allow-host", "bad\nhost.test"], "--allow-host"),
        (URL, ["--allow-host", "cdn.test\t"], "--allow-host"),
        (URL, ["--listing-candidate", MOVED] * 101, "100"),
        (URL, ["--listing-candidate", "https://other.test/item"], "--listing-candidate"),
        (URL, ["--replacement-url", MOVED], "--want sku --want price"),
        (
            URL,
            ["--want", "sku", "--want", "price", "--replacement-url", "//other.test/"],
            "--replacement-url",
        ),
        (URL, ["--since-run", "a" * 32, "--key-field", "sku"], "Unknown run_id"),
        (URL, ["--want", "sku", "--want", " sku "], "--want"),
        (URL, ["--want", "/bad~2escape"], "--want"),
        (URL, ["--field", "name=h1", "--field", " name =h2"], "--field"),
        (URL, ["--field-path", "price=relative"], "--field-path"),
        (URL, ["--timeout", "nan"], "timeout"),
    ],
)
def test_bad_scrape_input_stops_before_fetch(command, url, options, message):
    command("scrape", url, *options, code=3, error=message)
    assert not store.ROOT.exists()


@pytest.mark.parametrize(
    "flag",
    [
        "--out",
        "--row",
        "--next-selector",
        "--expected-gtin",
        "--replacement-url",
        "--replacement-sku",
        "--since-run",
        "--key-field",
    ],
)
def test_empty_arguments_do_not_disable_options_or_export_to_cwd(command, tmp_path, flag):
    for value in ("", "  "):
        command("scrape", URL, flag, value, code=2, error=flag)
    assert not list(tmp_path.iterdir())


def test_invalid_output_directory_stops_before_fetch(command, tmp_path):
    file = tmp_path / "existing"
    file.write_text("preserve me")
    for target in (file, file / "child"):
        command("scrape", URL, "--out", target, code=3, error="--out")
    assert file.read_text() == "preserve me"


def test_section_paging_and_verification_require_the_right_target(command):
    root = store.start_run()
    sections = store.write_sections(root, {"records": [{"n": 1}, {"n": 2}], "pages": [{"page": 1}]})
    store.save_index(root, {"status": "ok"}, sections)
    run = root.name
    assert command("read", run, "--offset", "1", "--limit", "1")["sections"] == {"pages": 1}
    assert command("read", run, "--section", "missing", code=2)["status"] == "unknown_section"
    section = ("read", run, "--section", "records")
    assert command(*section, "--offset", "1", "--limit", "1", "--verify-full")["rows"] == [{"n": 2}]
    assert command(*section, "--char-offset", "2")["json_fragment"] == 'n":1}'
    command(*section, "--limit", "101", code=3, error="limit")
    command("read", run, "--section", "", code=2, error="--section")
    command("read", run, "--verify-full", code=3, error="--section")
    command("read", run, "--char-offset", "1", code=3, error="--section")


@pytest.mark.parametrize("mode", ["--review-task", "--replay", "--product-reference", "--product-references"])
def test_conflicts_are_reported_before_opening_reference_files(command, mode):
    option = [mode, "missing.json"] if mode.startswith("--product") else [mode]
    for args in (["--verify-full"], ["--offset", "0"], ["--limit", "25"], ["--char-offset", "1"]):
        command("read", "a" * 32, *option, *args, code=3, error=args[0])
    other = "--replay" if mode == "--review-task" else "--review-task"
    command("read", "a" * 32, *option, other, code=2, error="not allowed")
    command("read", "a" * 32, *option, "--section", "records", code=2, error="not allowed")


@pytest.mark.parametrize("contents", ["null", "{}", '{"sections":[]}', '{"sections":{"records":{}}}'])
def test_malformed_saved_run_gives_a_cli_error(command, contents):
    root = store.start_run()
    (root / "index.json").write_text(contents)
    command("read", root.name, code=3, error="saved run")
    command("scrape", URL, "--since-run", root.name, "--key-field", "sku", code=3, error="saved run")


def test_malformed_replay_metadata_gives_a_cli_error(command):
    root = store.start_run()
    store.save_index(root, {"replay": None}, {})
    for mode in ("--review-task", "--replay"):
        command("read", root.name, mode, code=3, error="saved run")


def test_reference_count_and_file_size_are_bounded(command, tmp_path):
    file = tmp_path / "offers.json"
    for option, size in (("--product-reference", 16), ("--product-references", 400)):
        file.write_bytes(b" " * (size * 1024 + 1))
        command("read", "a" * 32, option, file, code=3, error=f"{size} KiB")
    for payload in ([], [{}] * 25000):
        file.write_text(json.dumps(payload))
        command("read", "a" * 32, "--product-references", file, code=3, error="1–25")
    file.write_text(json.dumps([{"x" * 12000: "ignored"}]))
    command("read", "a" * 32, "--product-references", file, code=3, error="Unexpected field")


@pytest.mark.parametrize("depth", [2, 2000])
def test_nested_arrays_are_not_reference_objects(command, tmp_path, depth):
    file = tmp_path / "offers.json"
    file.write_text("[" * depth + "]" * depth)
    command("read", "a" * 32, "--product-references", file, code=3, error="1–25 product reference objects")


def test_scrape_replay_and_independent_review(command, monkeypatch, tmp_path):
    def respond(request):
        assert request.url.host == "shop.test"
        return httpx.Response(404) if request.url.path == "/robots.txt" else httpx.Response(200, html=OFFER)

    async def offline(policy, **options):
        policy.delay = 0
        options["use_memory"] = False
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            transport = Transport(policy, client=client)
            transport.public_address = AsyncMock(return_value=True)
            return await scrape_pages(policy, transport=transport, **options)

    monkeypatch.setattr(keychain, "scrape_pages", offline)
    result = command(
        "scrape",
        URL,
        "--render",
        "off",
        "--want",
        "sku",
        "--want",
        "price",
        "--want",
        "availability",
        "--capture-replay",
        "--replacement-url",
        MOVED,
        "--replacement-sku",
        "0012",
        "--listing-candidate",
        MOVED,
    )
    run = result["run_id"]
    assert command("read", run, "--replay")["status"] == "unchanged"
    task = command("read", run, "--review-task")["data"]
    assert {"sku", "price", "availability"}.isdisjoint(task)
    reference = dict(
        run_id=run,
        snapshot_sha256=task["snapshot_sha256"],
        source="reviewer",
        judgment="same",
        sku="0012",
        price="9",
        currency="USD",
        availability="InStock",
    )
    file = tmp_path / "offer.json"
    file.write_text(json.dumps(reference))
    assert command("read", run, "--product-reference", file)["status"] == "match"
    file.write_text(json.dumps(reference | {"price": "10"}))
    assert command("read", run, "--product-reference", file, code=2)["status"] == "mismatch"
    duplicate = '{"judgment":"different",' + json.dumps(reference)[1:]
    for option, data in (("--product-reference", duplicate), ("--product-references", f"[{duplicate}]")):
        file.write_text(data)
        command("read", run, option, file, code=3, error="Duplicate")
