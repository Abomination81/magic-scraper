"""Offline end-to-end compact scrape checks. Run with python -m examples.accuracy_benchmark."""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from difflib import SequenceMatcher
from functools import partial
import json
from pathlib import Path
from statistics import median, quantiles
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import httpx

from magic_scraper import keychain_results
from magic_scraper.keychain import read_result, scrape

if __package__:
    from .accuracy_fixtures import CASES, ORIGIN, Case
else:
    from accuracy_fixtures import CASES, ORIGIN, Case


def canonical(value):
    # Avoid Python's True == 1 and distinguish nested nulls from absent keys.
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


def score(expected: list[dict], actual: list[dict]) -> dict:
    """Compare in source order. Each top-level field, including a nested value, is one check."""
    counts = Counter(
        expected_rows=len(expected),
        actual_rows=len(actual),
        exact_rows=0,
        wrong_rows=0,
        missing_rows=0,
        extra_rows=0,
        correct_fields=0,
        wrong_fields=0,
        missing_fields=0,
        extra_fields=0,
    )
    differences = []
    # Anchor exact rows first so an insertion doesn't corrupt every subsequent comparison.
    match = SequenceMatcher(
        None, list(map(canonical, expected)), list(map(canonical, actual)), autojunk=False
    )
    for op, i, end, j, stop in match.get_opcodes():
        if op == "equal":
            counts["exact_rows"] += end - i
            counts["correct_fields"] += sum(map(len, expected[i:end]))
            continue
        pairs = min(end - i, stop - j)
        counts["wrong_rows"] += pairs
        counts["missing_rows"] += end - i - pairs
        counts["extra_rows"] += stop - j - pairs
        for offset in range(max(end - i, stop - j)):
            target = expected[i + offset] if i + offset < end else {}
            found = actual[j + offset] if j + offset < stop else {}
            counts["missing_fields"] += len(target.keys() - found.keys())
            counts["extra_fields"] += len(found.keys() - target.keys())
            for field in target.keys() & found.keys():
                correct = canonical(target[field]) == canonical(found[field])
                counts["correct_fields" if correct else "wrong_fields"] += 1
            differences.append({"expected": target, "actual": found, "position": i + offset})
    counts["false_positive_rows"] = len(actual) - counts["exact_rows"]
    counts["false_positive_fields"] = counts["wrong_fields"] + counts["extra_fields"]
    counts["expected_fields"] = sum(map(len, expected))
    counts["actual_fields"] = sum(map(len, actual))
    return {"counts": dict(counts), "differences": differences}


async def records(result):
    total = result["sections"].get("records", 0)
    output = []
    while len(output) < total:
        chunk = await read_result(result["run_id"], "records", offset=len(output), limit=5)
        if not chunk.get("rows") or chunk["total"] != total:
            raise ValueError("Missing records or inconsistent saved count")
        output.extend(chunk["rows"])
        if chunk.get("next_offset") != (len(output) if len(output) < total else None):
            raise ValueError("Inconsistent saved cursor")
    return output


async def _check(case: Case, *, strict=False) -> dict:
    seen = []

    def respond(request):
        if request.method != "GET" or not str(request.url).startswith(ORIGIN + "/"):
            raise ValueError(f"Unexpected request {request}")
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        path = request.url.raw_path.decode()
        seen.append(path)
        page = case.pages[path]
        return httpx.Response(200, content=page.body.encode(), headers=page.headers)

    start = perf_counter()
    actual = []
    errors = []
    options = dict(case.options)
    if strict:
        # Supply the column names and expected count only, never the expected values.
        options.update(case.strict_options, strict=True, expected_total=len(case.expected))
        if not options.get("fields") and not options.get("want"):
            options.setdefault("required_fields", sorted(set.intersection(*(set(r) for r in case.expected))))
    try:
        client = partial(httpx.AsyncClient, transport=httpx.MockTransport(respond), trust_env=False)
        with patch.object(httpx, "AsyncClient", client):
            result = await scrape(
                ORIGIN + next(iter(case.pages)),
                render="off",
                use_memory=False,
                allow_private=True,
                max_pages=10,
                **options,
            )
            if result["status"] != "ok":
                errors.append(f"{result['status']} {result['stop']} {result.get('warnings', [])}")
            if seen != list(case.pages) or result["pages"] != len(case.pages):
                errors.append(f"Expected {list(case.pages)}, fetched {seen}, parsed {result['pages']}")
            actual = await records(result)
            if not all(isinstance(row, dict) for row in actual):
                raise ValueError("Non-object records")
    except Exception as exc:
        errors.append(f"{type(exc).__name__}: {exc}")
        actual = []
    elapsed = (perf_counter() - start) * 1000
    metrics = score(case.expected, actual)
    return dict(
        name=case.name,
        group=case.group,
        ms=round(elapsed, 3),
        errors=errors,
        passed=not errors and not metrics["differences"],
        **metrics,
    )


def summarize(results):
    totals = Counter()
    for result in results:
        totals.update(result["counts"])
    times = [r["ms"] for r in results]
    return dict(
        cases=len(results),
        passed=sum(r["passed"] for r in results),
        **totals,
        row_precision=totals["exact_rows"] / max(1, totals["actual_rows"]),
        row_recall=totals["exact_rows"] / max(1, totals["expected_rows"]),
        field_precision=totals["correct_fields"] / max(1, totals["actual_fields"]),
        field_recall=totals["correct_fields"] / max(1, totals["expected_fields"]),
        field_accuracy=totals["correct_fields"] / (totals["expected_fields"] + totals["extra_fields"]),
        total_ms=round(sum(times), 3),
        median_ms=median(times),
        p95_ms=round(quantiles(times, n=100, method="inclusive")[94], 3) if len(times) > 1 else times[0],
    )


async def run(cases=CASES, *, strict=False):
    with (
        TemporaryDirectory(prefix="accuracy-") as root,
        patch.object(keychain_results, "ROOT", Path(root) / "runs"),
    ):
        results = [await _check(case, strict=strict) for case in cases]
    by_group = {
        group: summarize([item for item in results if item["group"] == group])
        for group in sorted({item["group"] for item in results})
    }
    return {"summary": summarize(results), "groups": by_group, "results": results}


def main(cases=CASES, *, strict=False):
    report = asyncio.run(run(cases, strict=strict))
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return int(any(not result["passed"] for result in report["results"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--strict", action="store_true")
    raise SystemExit(main(strict=parser.parse_args().strict))
