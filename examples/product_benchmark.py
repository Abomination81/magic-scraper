"""Offline scorer for a local copy of scrapinghub/product-extraction-benchmark/dataset."""

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from decimal import Decimal, InvalidOperation
import gzip
import hashlib
import json
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

FIELDS = ("price", "sku", "availability")


def value(field, raw):
    if raw is None or isinstance(raw, (dict, list, bool)):
        return None
    text = str(raw).strip()
    if field == "price":
        try:
            price = Decimal(text)
            return str(price.normalize()) if price.is_finite() else None
        except InvalidOperation:
            return None
    if field == "availability":
        text = text.rstrip("/").rsplit("/", 1)[-1]
    return text or None


def _missing(reason, status=None):
    result = {"input_status": reason, "output": {}, "rows": 0, "error": reason, "ms": 0}
    if type(status) is int and 100 <= status <= 599:
        result["http_status"] = status
    return result


def extract(task):
    from magic_scraper.page_audit import coverage, strict_review
    from magic_scraper.page_extract import extract_page, selectors
    from magic_scraper.page_sniper import apply_sniper_schema, parse_want_schema

    file, url, *metadata = task
    receipt = metadata[0] if metadata else {}
    if receipt.get("ok") is False or receipt.get("success") is False:
        # Never infer a challenge from an empty capture or score a stale file after a failed fetch.
        reason = receipt.get("stop")
        if reason not in (
            "challenge",
            "forbidden",
            "not_found",
            "rate_limited",
            "robots_disallow",
            "robots_unavailable",
        ):
            reason = "fetch_failed"
        return _missing(reason, receipt.get("status_code"))
    start = time.perf_counter()
    try:
        with gzip.open(file, "rb") as f:
            body = f.read(12_000_001)
        if not body.strip():
            return _missing("empty_snapshot")
        if len(body) > 12_000_000:
            return _missing("snapshot_too_large")
    except FileNotFoundError:
        return _missing("missing_snapshot")
    except (OSError, EOFError):
        return _missing("invalid_snapshot")
    try:
        page = extract_page(
            body.decode("utf-8", errors="replace"), url, {"content-type": "text/html"}, selectors("", {}, "")
        )
        report = apply_sniper_schema(
            page.sections, parse_want_schema(list(FIELDS)), method=page.method, kind=page.kind
        )
        records = page.sections.get("records", [])
        # The benchmark asks for one product. Never select a row using a label.
        row = records[0] if len(records) == 1 and report.get("selected_source") else {}
        output = {k: v for k in FIELDS if (v := value(k, row.get(k))) is not None}
        result = dict(
            output=output,
            source=report.get("selected_source"),
            rows=len(records),
            field_sources=report.get("field_sources", {}),
            basis=report.get("field_basis", {}),
            conflicts=report.get("conflicting_fields", []),
        )
        summary = dict(sniper=report, warnings=list(page.warnings), status="ok", stop="end")
        page.sections["pages"] = [{"ranges": {}, "kind": "html"}]
        summary["coverage"] = coverage(summary, page.sections, expected_total=1, required_fields=list(FIELDS))
        strict_review(summary, page.sections)
        result["strict"] = summary["strict"]
    except Exception as exc:
        result = dict(output={}, error=type(exc).__name__)
    return dict(result, input_status="saved_html", ms=round((time.perf_counter() - start) * 1000, 2))


def score(labels, predictions):
    metrics = {}
    if labels.keys() != predictions.keys():
        raise ValueError("Missing or unexpected pages")
    for field in FIELDS:
        tp = fp = fn = 0
        for key, truth in labels.items():
            expected = {v for x in truth.get(field, []) if (v := value(field, x)) is not None}
            predicted = value(field, predictions[key].get(field))
            if predicted is not None and predicted in expected:
                tp += 1
            else:
                fp += int(predicted is not None)
                fn += int(bool(expected))
        metrics[field] = dict(
            tp=tp,
            fp=fp,
            fn=fn,
            precision=round(tp / max(1, tp + fp), 4),
            recall=round(tp / max(1, tp + fn), 4),
            f1=round(2 * tp / max(1, 2 * tp + fp + fn), 4),
        )
    return metrics


def page_results(labels, results):
    """Count each input exactly once. Empty, failed and multi-record pages cannot pass."""
    if labels.keys() != results.keys():
        raise ValueError("Missing or unexpected pages")
    exact = 0
    counts = Counter()
    for key, label in labels.items():
        result = results[key]
        row = result["output"]
        active = bool(row) and result.get("rows") == 1 and not result.get("error")
        counts["with_record"] += int(active)
        counts["errors"] += int(bool(result.get("error")))
        correct = active
        for field in FIELDS:
            expected = {v for x in label.get(field, []) if (v := value(field, x)) is not None}
            actual = value(field, row.get(field))
            if actual is None and not expected:
                counts["absent_on_both"] += 1
            elif actual in expected:
                counts["matched"] += 1
            else:
                correct = False
                counts["missing" if actual is None else "different" if expected else "unexpected"] += 1
        exact += int(correct)
    return dict(
        attempted=len(labels),
        with_record=counts["with_record"],
        errors=counts["errors"],
        exact=exact,
        inexact=len(labels) - exact,
        fields={f: counts[f] for f in ("matched", "missing", "different", "unexpected", "absent_on_both")},
    )


def holdout_score(labels, predictions):
    """Keep every page for a hostname on the same side of the split."""
    hosts = {k: urlsplit(t["url"]).hostname for k, t in labels.items()}
    selected = {
        k: host
        for k, host in hosts.items()
        if host and int(hashlib.sha256(host.encode()).hexdigest(), 16) % 3 == 0
    }
    return dict(
        pages=len(selected),
        hosts=len(set(selected.values())),
        metrics=score({k: labels[k] for k in selected}, {k: predictions[k] for k in selected}),
    )


def reviewed_labels(dataset, labels, review_path):
    """Bind each independent annotation to its original label, URL and uncompressed HTML."""
    review = json.loads(review_path.read_text(encoding="utf-8"))
    if not isinstance(review, list) or not review:
        raise ValueError("Expected a nonempty list of snapshot reviews")
    revised = dict(labels)
    seen = set()
    for entry in review:
        key, field = entry["id"], entry["field"]
        if key not in labels or not re.fullmatch("[a-f0-9]{64}", key) or field not in FIELDS:
            raise ValueError("Unknown snapshot or field in review")
        if (key, field) in seen:
            raise ValueError("Duplicate review for a snapshot field")
        seen.add((key, field))
        label = labels[key]
        if (
            label.get(field, []) != entry["original"]
            or hashlib.sha256(label["url"].encode()).hexdigest() != entry["url_sha256"]
        ):
            raise ValueError(f"Original label or URL changed for {key}")
        replacements = entry["reviewed"]
        if (
            not isinstance(replacements, list)
            or not replacements
            or any(not isinstance(item, str) or value(field, item) is None for item in replacements)
        ):
            raise ValueError("Expected explicit nonempty reviewed values")
        with gzip.open(dataset / "html" / f"{key}.html.gz", "rb") as stream:
            body = stream.read(12_000_001)
        if (
            not body.strip()
            or len(body) > 12_000_000
            or hashlib.sha256(body).hexdigest() != entry["html_sha256"]
        ):
            raise ValueError(f"HTML changed for {key}")
        markers = entry["markers"]
        if (
            not isinstance(markers, list)
            or len(markers) < 2
            or not entry["reason"].strip()
            or any(not marker.strip() or marker.encode() not in body for marker in markers)
        ):
            raise ValueError(f"Review evidence missing for {key}")
        revised[key] = {**revised[key], field: replacements}
    return revised


def run(dataset, jobs, predictions_out=None, *, review=None):
    labels = json.loads((dataset / "ground-truth.json").read_text())
    if not labels or any(not re.fullmatch("[a-f0-9]{64}", key) for key in labels):
        raise ValueError("Invalid snapshot identifiers")
    log = dataset / "fetch-log.json"
    receipts = json.loads(log.read_text()) if log.is_file() else {}
    if not isinstance(receipts, dict) or any(
        key not in labels
        or not isinstance(entry, dict)
        or entry.get("url", labels[key]["url"]) != labels[key]["url"]
        for key, entry in receipts.items()
    ):
        raise ValueError("Fetch log does not match the labeled URLs")
    tasks = [
        (dataset / "html" / f"{key}.html.gz", truth["url"], receipts.get(key, {}))
        for key, truth in labels.items()
    ]
    start = time.perf_counter()
    with ProcessPoolExecutor(max_workers=jobs) as pool:
        results = dict(zip(labels, pool.map(extract, tasks), strict=True))
    seconds = time.perf_counter() - start
    if predictions_out:
        predictions_out.write_text(json.dumps(results, indent=2))
    predictions = {k: r["output"] for k, r in results.items()}
    accepted = {k: r["output"] for k, r in results.items() if r.get("strict", {}).get("accepted")}
    metrics = {"magic_scraper": score(labels, predictions)}
    for filename in sorted((dataset / "output").glob("*.json")):
        metrics[filename.stem] = score(labels, json.loads(filename.read_text()))
    report = dict(
        mode="offline",
        input_status=dict(Counter(r["input_status"] for r in results.values())),
        pages=len(labels),
        page_results=page_results(labels, results),
        hosts=len({urlsplit(t["url"]).hostname for t in labels.values()}),
        seconds=round(seconds, 2),
        workers=jobs,
        errors=dict(Counter(r["error"] for r in results.values() if "error" in r)),
        metrics=metrics,
        strict_batch=dict(
            accepted_pages=len(accepted),
            withheld_pages=len(labels) - len(accepted),
            metrics=score(labels, {k: accepted.get(k, {}) for k in labels}),
            reasons=dict(
                Counter(reason for r in results.values() for reason in r.get("strict", {}).get("reasons", []))
            ),
        ),
        hostname_subset=holdout_score(labels, predictions),
    )
    if review is not None:
        revised = reviewed_labels(dataset, labels, review)
        report["reviewed"] = {
            "changed_pages": sum(revised[key] != label for key, label in labels.items()),
            "page_results": page_results(revised, results),
            "metrics": score(revised, predictions),
        }
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--jobs", type=int, default=2, choices=range(1, 9))
    parser.add_argument("--predictions", type=Path)
    parser.add_argument(
        "--review",
        type=Path,
        help="Also report a separate snapshot review score. Original labels still govern pass/fail.",
    )
    parser.add_argument(
        "--require-exact", action="store_true", help="Fail if any page is missing or differs from its labels"
    )
    parser.add_argument(
        "--min-f1", type=float, default=0.0, help="Fail if any requested field is below this F1"
    )
    args = parser.parse_args()
    if not 0 <= args.min_f1 <= 1:
        parser.error("--min-f1 must be between 0 and 1")
    report = run(args.dataset, args.jobs, args.predictions, review=args.review)
    print(json.dumps(report, indent=2))
    below = any(m["f1"] < args.min_f1 for m in report["metrics"]["magic_scraper"].values())
    raise SystemExit(
        int(bool(report["errors"]) or below or (args.require_exact and report["page_results"]["inexact"] > 0))
    )
