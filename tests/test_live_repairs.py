"""Regressions for product markup, redirects and interrupted Chromium requests."""

import asyncio
from pathlib import Path

import pytest

from magic_scraper import keychain_results
from magic_scraper.keychain import scrape
from magic_scraper.page_extract import extract_html, selectors


def product(markup):
    return extract_html(
        "<main>" + markup + "</main>", "https://shop.test/item", selectors("", {}, "")
    ).sections["product_details"][0]


def test_price_unit_is_bound_to_the_displayed_offer():
    markup = (
        '<ul id="price-list"><li class="price"><span>50.00€</span></li><li class="price-tax">45€</li></ul>'
    )
    markup += '<span class="product-sku">SKU: 0638</span>'
    result = product(markup)
    assert (result["sku"], result["price"], result["price_currency"]) == ("0638", "50.00", "EUR")
    assert "price_currency" not in product(markup.replace("50.00€", "$50.00"))
    assert "price_currency" not in product(markup + '<meta property="product:price:amount" content="12">')


def test_currency_event_must_match_sku_and_price():
    markup = '<span class="product-sku">A-123</span><div class="product-price">$13.64</div>'
    event = """<div data-gtmdata='{"item_id":"A-123","price":13.64,"currency":"CAD"}'></div>"""
    assert product(markup + event)["price_currency"] == "CAD"
    for unrelated in (
        event.replace("123", "456"),
        event.replace("13.64", "13.65"),
        event + event.replace("CAD", "USD"),
        event.replace('"CAD"', '"USD","currency":"CAD"'),
        "<aside>" + event + "</aside>",
    ):
        assert "price_currency" not in product(markup + unrelated)


def test_gtin_is_recovered_as_text_only_in_linked_data():
    body = """<script type="application/ld+json">
        {"@type":"Product","sku":"A-4","offers":{"gtin12":012345678901,"price":"42.00"}}
        </script>"""
    page = extract_html(body, "https://shop.test/", selectors("", {}, ""))
    assert page.sections["json_ld"][0]["offers"]["gtin12"] == "012345678901"
    assert page.sections["product_details"][0]["price"] == "42.00"
    assert "repaired_json_ld_gtin" in page.warnings
    for change in ["gtin13", "priceValue", "sku"]:
        page = extract_html(body.replace("gtin12", change), "https://shop.test/", selectors("", {}, ""))
        assert "json_ld" not in page.sections and "invalid_embedded_json" in page.warnings


@pytest.fixture
async def shop(tmp_path, monkeypatch):
    api = pytest.importorskip("playwright.async_api")
    async with api.async_playwright() as pw:
        if not Path(pw.chromium.executable_path).is_file():
            pytest.skip("Chromium unavailable")
    monkeypatch.setattr(keychain_results, "ROOT", tmp_path / "runs")
    hits = []

    async def serve(reader, writer):
        try:
            req = await reader.readuntil(b"\r\n\r\n")
            path = req.split()[1].decode()
            hits.append(path)
            status, headers, mime = "200 OK", "", "text/html"
            body = b'<main data-sku="A-123" data-price="9"></main>'
            if path == "/robots.txt":
                mime, body = "text/plain", b"User-agent: *\nAllow: /"
            elif (path == "/recover" and hits.count(path) == 1) or path == "/empty":
                return
            elif path == "/error":
                body += b"<script>throw new TypeError('sensitive-123')</script>"
            elif path == "/lazy":
                body = b"""<div id="__nuxt"></div><script>
                    setTimeout(() => {
                      document.querySelector('#__nuxt').innerHTML =
                        '<main data-sku="W-82" data-price="14.95">Wool hat</main>'
                    }, 1100)
                    </script>"""
            elif path == "/blank":
                body = b'<div id="app"></div><script>void 0</script>'
            elif path == "/static":
                body += b'<div id="root"></div><script>void 0</script>'
            elif path == "/product/green-cup":
                body = b"""<main>Green Cup</main><script>
                    fetch('/search/suggestions');
                    fetch('/lookup', {
                      method: 'POST', headers: {'content-type': 'application/json'},
                      body: JSON.stringify({path: location.pathname})
                    }).catch(() => {});
                    </script>"""
            elif path == "/search/suggestions":
                mime = "application/json"
                body = b'{"products":[{"id":"other","price":999},{"id":"unrelated","price":888}]}'
            elif path == "/lookup":
                mime = "application/json"
                body = b"""{"meta":{"canonical":"/product/green-cup","micro_marking":{"product":{
                  "slug":"green-cup","code":"0012","name":"Green Cup","price":14,
                  "categories":[{"slug":"housewares"},{"slug":"gifts"}]
                }}}}"""
            elif path == "/denied":
                status, body = "403 Forbidden", b"No entry"
            elif path == "/notice":
                body = "<title>Вы не робот?</title><main>Visitor review required</main>".encode()
                mime = "text/html; charset=utf-8"
            elif path == "/old":
                status, headers, body = "301 Moved Permanently", "Location: /\r\n", b""
            elif path == "/":
                body = b"<main>Shop homepage</main>"
            elif path == "/short":
                body = b"partial"
            length = len(body) + (20 if path == "/short" else 0)
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Type: {mime}\r\n{headers}Content-Length: {length}\r\nConnection: close\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
        root = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"

        async def run(path, *, read_paths=(), **options):
            return await scrape(
                root + path,
                want=["price", "sku"],
                allowed_read_posts=[root + read for read in read_paths],
                allow_private=True,
                render="always",
                use_memory=False,
                **options,
            )

        yield run, hits


async def test_product_lookup_requires_explicit_read_and_excludes_suggestions(shop):
    run, hits = shop
    blocked = await run("/product/green-cup")
    assert "/lookup" not in hits and "/search/suggestions" in hits
    assert not blocked.get("preview", {}).get("records")
    result = await run("/product/green-cup", read_paths=["/lookup"])
    assert hits.count("/lookup") == 1 and hits.count("/search/suggestions") == 2
    assert result["preview"]["records"] == [{"sku": "0012", "price": "14"}]
    assert result["sniper"]["field_basis"]["sku"] == "product_code"


async def test_idle_browser_waits_for_empty_application_root(shop):
    run, hits = shop
    result = await run("/lazy", timeout=4)
    assert result["preview"]["records"] == [{"sku": "W-82", "price": "14.95"}]
    assert result["rendering"]["app_readiness"] == {"ready": 1}
    assert hits == ["/robots.txt", "/lazy"]


async def test_app_wait_is_bounded_and_does_not_delay_static_offers(shop):
    run, hits = shop
    async with asyncio.timeout(8):
        empty = await run("/blank", timeout=1)
        static = await run("/static", timeout=1)
    assert empty["rendering"]["app_readiness"] == {"timed_out": 1}
    assert empty["stop"] == "results_unavailable"
    assert "app_readiness" not in static["rendering"]
    assert static["preview"]["records"] == [{"sku": "A-123", "price": "9"}]
    assert hits == ["/robots.txt", "/blank", "/robots.txt", "/static"]


async def test_one_retry_recovers_an_interrupted_document(shop):
    run, hits = shop
    result = await run("/recover")
    assert hits == ["/robots.txt", "/recover", "/recover"], result
    assert result["rendering"]["retried_errors"] == {"NetworkError": 1}
    assert result["preview"]["records"] == [{"sku": "A-123", "price": "9"}]


@pytest.mark.parametrize(
    ("path", "limit", "attempts"), [("/empty", 4, 2), ("/recover", 2, 1), ("/denied", 4, 1), ("/short", 4, 1)]
)
async def test_document_retries_respect_limits_and_response_headers(shop, path, limit, attempts):
    run, hits = shop
    result = await run(path, max_requests=limit)
    assert hits == ["/robots.txt"] + [path] * attempts, result
    assert result["pages"] == 0 and result["requests"] == len(hits)


async def test_product_redirect_without_an_offer_is_reported(shop):
    run, hits = shop
    result = await run("/old")
    assert hits == ["/robots.txt", "/old", "/"]
    assert result["recovery"]["action"] == "verify_product_destination"
    assert "product_redirect_to_home" in result["warnings"]
    assert result["sniper"]["no_match_reason"] == "product_redirect_to_home"


async def test_empty_product_notice_is_for_manual_review_only(shop):
    run, hits = shop
    result = await run("/notice")
    assert hits == ["/robots.txt", "/notice"]
    assert result["recovery"] == {"action": "manual_review"}
    assert result["sniper"]["no_match_reason"] == "verification_notice"
    assert not result.get("preview", {}).get("records")


async def test_script_failure_exposes_only_the_class(shop):
    run, _ = shop
    result = await run("/error")
    assert result["rendering"]["script_errors"] == {"TypeError": 1}
    assert "sensitive-123" not in str(result)
    assert result["preview"]["records"] == [{"sku": "A-123", "price": "9"}]


def test_offer_qualifiers_survive_projection_without_becoming_request_fields():
    from magic_scraper.page_sniper import apply_sniper_schema, parse_want_schema

    sections = {
        "product_details": [{"product_id": "98765", "price": "11", "order_option": "special_order"}],
        "product_evidence": [{"minimum_offer": {"variant_sku": "X-2", "price": "11"}}],
    }
    report = apply_sniper_schema(
        sections, parse_want_schema(["price", "sku"]), method="product_details", kind="html"
    )
    assert "sku" in report["missing_fields"]
    assert report["minimum_offer"]["variant_sku"] == "X-2"
    assert report["offer_context"] == {"order_option": "special_order"}
