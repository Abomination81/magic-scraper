"""Exercise the accuracy oracle and the compact HTTP-to-saved-records path."""

from dataclasses import replace
import gzip
import json
import socket

import httpx
import pytest

from examples import accuracy_benchmark as benchmark
from examples.accuracy_fixtures import CASES, api
from magic_scraper import keychain_results


def test_product_benchmark_keeps_failed_fetches_distinct_from_empty_snapshots(tmp_path):
    from examples.product_benchmark import run

    folder = tmp_path / "html"
    folder.mkdir()
    keys = [str(i) * 64 for i in range(5)]
    labels = {k: {"url": "https://shop.test/" + k, "sku": ["AB09"]} for k in keys}
    (tmp_path / "ground-truth.json").write_text(json.dumps(labels))
    body = b'<html><body><span itemprop="sku">AB09</span></body></html>'
    for key, contents in zip(keys[:4], [body, b"", b"", body], strict=True):
        (folder / f"{key}.html.gz").write_bytes(gzip.compress(contents))
    log = {
        keys[1]: {"success": False, "reason": "No response"},
        keys[3]: {"ok": False, "stop": "challenge", "status_code": 403},
    }
    (tmp_path / "fetch-log.json").write_text(json.dumps(log))
    dest = tmp_path / "predictions.json"
    report = run(tmp_path, 2, dest)
    results = json.loads(dest.read_text())
    assert set(results) == set(keys)
    assert report["page_results"]["attempted"] == 5
    assert report["page_results"]["exact"] == 1
    assert report["input_status"] == {
        "saved_html": 1,
        "fetch_failed": 1,
        "empty_snapshot": 1,
        "challenge": 1,
        "missing_snapshot": 1,
    }
    assert results[keys[3]]["http_status"] == 403
    assert all(not results[k]["output"] for k in keys[1:])
    assert report["mode"] == "offline"


def test_product_score_counts_incorrect_values_as_misses_and_false_positives():
    from examples.product_benchmark import score

    labels = {
        "a": {"price": ["12.99", "13"]},
        "b": {"price": ["1"]},
        "c": {"price": ["3"]},
        "d": {"price": [None]},
    }
    predicted = {"a": {"price": 13.0}, "b": {"price": "2"}, "c": {}, "d": {"price": 5}}
    result = score(labels, predicted)["price"]
    assert (result["tp"], result["fp"], result["fn"]) == (1, 2, 2)
    assert result["f1"] == 0.3333


def test_wrong_missing_and_unexpected_fields_are_separate():
    expected = [{"id": "A", "price": 5, "available": False, "note": None, "details": {"qty": 2}}]
    actual = [{"id": "A", "price": 6, "available": 0, "ad": True, "details": {"qty": 3}}]
    result = benchmark.score(expected, actual)
    counts = result["counts"]
    assert counts["wrong_rows"] == counts["false_positive_rows"] == 1
    assert counts["correct_fields"] == 1
    assert counts["missing_fields"] == counts["extra_fields"] == 1
    assert counts["wrong_fields"] == 3
    assert counts["false_positive_fields"] == 4
    assert result["differences"][0]["actual"]["price"] == 6


def test_duplicate_and_missing_rows_do_not_shift_later_matches():
    a, b, c, d = [{"id": n, "stock": 0} for n in range(4)]
    result = benchmark.score([a, b, c, d], [a, a, b, d])["counts"]
    assert result["exact_rows"] == 3
    assert result["extra_rows"] == result["missing_rows"] == result["false_positive_rows"] == 1
    assert result["extra_fields"] == result["missing_fields"] == 2
    assert result["correct_fields"] == 6
    assert result["wrong_fields"] == 0


def test_cli_fails_on_bad_ground_truth_past_preview(capsys):
    fixture = next(case for case in CASES if case.name == "ranks.csv")
    altered = replace(fixture, expected=[*fixture.expected[:-1], {"team": "Bee", "wins": "99"}])
    assert benchmark.main([altered]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["summary"]["wrong_fields"] == 1
    assert report["summary"]["field_accuracy"] == 21 / 22
    assert report["results"][0]["differences"][0]["position"] == 10


@pytest.mark.parametrize(
    ("index", "period", "field"),
    [(0, "monthly", "listPrice"), (0, "annual", "salePrice"), (1, "monthly", "salePrice")],
    ids=["sale-vs-list", "monthly-vs-annual", "adjacent-products"],
)
def test_strict_cli_rejects_complete_price_swaps(capsys, index, period, field):
    fixture = next(case for case in CASES if case.name == "subscription-prices")
    path, page = next(iter(fixture.pages.items()))
    body = json.loads(page.body)
    monthly = body["items"][0]["monthly"]
    other = body["items"][index][period]
    monthly["salePrice"], other[field] = other[field], monthly["salePrice"]
    swapped = replace(fixture, pages={path: replace(page, body=json.dumps(body))})

    assert benchmark.main([swapped], strict=True) == 1
    result = json.loads(capsys.readouterr().out)["results"][0]
    assert not result["errors"] and not result["passed"]
    counts = result["counts"]
    assert counts["missing_fields"] == counts["extra_fields"] == 0
    assert counts["wrong_fields"] == counts["false_positive_fields"] == 2
    assert [diff["position"] for diff in result["differences"]] == sorted({0, index})


async def test_unregistered_page_fails_even_with_correct_first_row():
    case = api("incomplete", '{"items":[{"id":5}],"next":"/absent"}', [{"id": 5}])
    result = (await benchmark.run([case]))["results"][0]
    assert not result["passed"]
    assert "/absent" in str(result["errors"])


async def test_compact_benchmark_is_offline_and_isolated(tmp_path, monkeypatch):
    def reject_network(*args, **kwargs):
        raise AssertionError("Live network attempted")

    monkeypatch.setattr(socket, "getaddrinfo", reject_network)
    monkeypatch.setattr(socket.socket, "connect", reject_network)
    original_client = httpx.AsyncClient
    original_root = tmp_path / "untouched"
    monkeypatch.setattr(keychain_results, "ROOT", original_root)
    assert len({case.name for case in CASES}) == len(CASES) >= 100
    assert len({next(iter(case.pages.values())).body for case in CASES}) == len(CASES)
    assert all(case.expected and all(case.expected) for case in CASES)
    report = await benchmark.run()
    assert keychain_results.ROOT == original_root and not original_root.exists()
    assert httpx.AsyncClient is original_client
    failures = [r for r in report["results"] if not r["passed"]]
    assert not failures, failures
    summary = report["summary"]
    assert summary["passed"] == len(CASES)
    assert summary["exact_rows"] == sum(len(c.expected) for c in CASES)
    assert summary["correct_fields"] == sum(len(row) for c in CASES for row in c.expected)
    assert summary["field_accuracy"] == 1
