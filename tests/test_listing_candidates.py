"""Listing suggestions are bounded local comparisons, including for very close variants."""

import socket

import pytest

from magic_scraper.listing_candidates import rank_candidates

SHOP = "https://shop.test"
ORIGINAL = SHOP + "/old/blue-bottle-5.4/AB_12345-09.html"
MOVED = SHOP + "/product/blue-bottle-5.4/AB12345-09"


@pytest.mark.parametrize(
    ("source", "candidate"),
    [
        ("/puma-future-5.4/PU_106160%2F01.html", "/puma-future-5.4/PU106160-01.html"),
        ("/top-nike-hyper-femme/NI_AT3484-623.html", "/top-nike-hyper-femme/NIAT3484-623.html"),
        (
            "/shop/prod/crib-mattress/418295.htm?utm_source=feed&utm_medium=cse&cid=cse:feed",
            "/product/crib-mattress/418295",
        ),
    ],
)
def test_known_move_patterns_are_advisory_only(monkeypatch, source, candidate):
    def network(*args, **kwargs):
        pytest.fail("a ranking must not resolve or contact a host")

    monkeypatch.setattr(socket, "getaddrinfo", network)
    monkeypatch.setattr(socket, "socket", network)
    candidates = [SHOP + candidate]
    (result,) = rank_candidates(SHOP + source, candidates)
    assert set(result) == {"url", "score", "reason"}
    assert result["url"] == SHOP + candidate and 0 < result["score"] <= 100
    assert "review only" in result["reason"].lower() and "item code" in result["reason"]
    assert candidates == [SHOP + candidate]


def test_encoded_original_code_is_only_usable_with_the_same_slug_and_complete_code():
    source = ORIGINAL.replace("-09", "%2F09")
    wrong = [MOVED.replace("-09", "-10"), MOVED.replace("5.4", "5.5"), MOVED.replace("blue", "red")]
    assert rank_candidates(source, wrong) == []


def test_matching_slug_and_code_outrank_color_model_and_id_changes():
    values = [MOVED.replace("blue", "red"), MOVED.replace("5.4", "5.5"), MOVED.replace("09", "10")]
    results = rank_candidates(ORIGINAL, values + [MOVED])
    best, *others = results
    assert best["url"] == MOVED
    assert all(best["score"] > other["score"] for other in others)
    by_url = {item["url"]: item["reason"] for item in others}
    for url, change in zip(values, ["red", "5.5", "10"], strict=True):
        assert change in by_url[url] and "variant" in by_url[url]


def test_changed_route_preserving_model_and_item_outranks_nearby_wrong_item():
    original = (
        SHOP + "/ieen/computing/tablets-and-ereaders/tablets/ipad-pro-2020-512-gb-silver-10206131-pdt.html"
    )
    moved = SHOP + "/products/ipad-pro-2020-512-gb-silver-10206131.html"
    wrong = original.replace("2020", "2025").replace("10206131", "10292748")
    first, second = rank_candidates(original, [wrong, moved])
    assert first["url"] == moved and first["score"] > second["score"]
    assert "2025" in second["reason"] and "10292748" in second["reason"]


def test_subset_and_swapped_quantity_are_not_perfect_matches():
    original = SHOP + "/usd/soap-12-oz-5-pack"
    swap = SHOP + "/usd/soap-5-oz-12-pack"
    extra = original + "-xl"
    currency = original.replace("usd", "eur")
    results = {item["url"]: item for item in rank_candidates(original, [swap, extra, currency])}
    assert results[swap]["score"] < 100 and "reordered" in results[swap]["reason"]
    assert results[extra]["score"] < 100 and "xl" in results[extra]["reason"]
    assert "usd" in results[currency]["reason"] and "eur" in results[currency]["reason"]


def test_generic_word_does_not_connect_a_console_to_a_lamp_category():
    source = SHOP + "/consola-retro-tipo-joypad-sobremesa-ultra-MKI6IKW1N4.html?cgid=tecGamTorres#start=1"
    category = SHOP + "/decohogar/iluminacion/lamparas-escritorio-sobremesa/"
    same_id = SHOP + "/item/MKI6IKW1N4"
    assert [item["url"] for item in rank_candidates(source, [category, same_id])] == [same_id]


def test_same_host_and_product_route_do_not_connect_unrelated_ids():
    original = SHOP + "/dp/B00BRMIU7A"
    candidate = SHOP + "/blue-bottle/dp/B00BRMIU7A"
    wrong = original.replace("7A", "7B")
    assert rank_candidates(original, [wrong, SHOP + "/dp/"]) == []
    assert rank_candidates(original, [candidate, wrong])[0]["url"] == candidate


@pytest.mark.parametrize(
    "tail",
    ["?sku=09", "?pid=123", "?seller=me", "?lang=en", "#variant=123", "?cgid=a&cgid=b", "?utm_source=%0D"],
)
def test_never_drop_original_selectors_or_accept_destination_parameters(tail):
    assert rank_candidates(ORIGINAL + tail, [MOVED]) == []
    assert rank_candidates(ORIGINAL, [MOVED + tail]) == []


def test_skip_self_aliases_duplicate_paths_and_tracking_links():
    source = ORIGINAL + "?cgid=bar#start=1"
    urls = [ORIGINAL, ORIGINAL + "/", MOVED, MOVED + "/", MOVED.replace("-", "%2D"), MOVED + "?utm_source=x"]
    assert [r["url"] for r in rank_candidates(source, urls)] == [MOVED]


@pytest.mark.parametrize(
    "unsafe",
    [
        "http://shop.test",
        "https://shop.test.evil.test",
        "https://other.shop.test",
        "https://shop.test@evil.test",
        "https://name@shop.test",
        "https://shop.test:8443",
        "https://shop.test:bad",
        "https://[bad",
        "//shop.test",
        "javascript:alert(0)",
        "https://shop.test\\@evil.test",
        "https://shop.\ntest",
        SHOP + "/../new",
        SHOP + "/%2e%2e",
        SHOP + "/%252e%252e",
        SHOP + "/a%2fb",
        SHOP + "/a%5Cb",
        SHOP + "/a%23b",
        SHOP + "/%00",
        SHOP + "/%E2%80%AE",
        SHOP + "/%FF",
        SHOP + "/a\x7fb",
        SHOP + "/a\tb",
        SHOP + "/a b",
        SHOP + "/",
        SHOP + "/session",
        SHOP + "/logout",
        SHOP + "/admin",
        SHOP + "/" + "a" * 2048,
    ],
)
def test_unsafe_or_foreign_url_cannot_enter_review(unsafe):
    assert rank_candidates(ORIGINAL, [unsafe + "/blue-bottle-5.4/AB12345-09"]) == []
    assert rank_candidates(unsafe + "/blue-bottle-5.4/AB12345-09", [ORIGINAL]) == []


@pytest.mark.parametrize("host", ["localhost", "host.localhost", "127.0.0.1", "[::1]", "10.0.0.1", "a.local"])
def test_reject_local_origin_even_when_both_paths_share_it(host):
    origin = f"https://{host}"
    assert not rank_candidates(origin + "/old/blue-bottle", [origin + "/new/blue-bottle"])


def test_deterministic_ties_and_bounded_work():
    candidates = [SHOP + f"/{i:03}/blue-bottle-5.4/AB12345-09" for i in reversed(range(25))]
    assert rank_candidates(ORIGINAL, candidates) == rank_candidates(ORIGINAL, candidates[::-1])
    assert [r["url"] for r in rank_candidates(ORIGINAL, candidates)] == sorted(candidates)[:5]
    assert len(rank_candidates(ORIGINAL, candidates, limit=2)) == 2
    assert len(rank_candidates(ORIGINAL, candidates, limit=10000)) == 20
    assert rank_candidates(ORIGINAL, candidates, limit=0) == []
    assert rank_candidates(ORIGINAL, candidates, limit=-1) == []
    assert rank_candidates(ORIGINAL, [ORIGINAL] * 100 + [MOVED]) == []
