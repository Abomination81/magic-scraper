"""Compare public CSS extraction APIs on preloaded synthetic HTML. Print JSON to stdout."""

import argparse
from collections import Counter
from contextlib import redirect_stdout
import hashlib
from html import escape
from importlib.metadata import version
import json
from pathlib import Path
import platform
import resource
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns

ENGINES = ("magic_scraper", "magic_scraper_fast_css", "scrapy", "crawl4ai")
PRODUCTS, PAGE_SIZE = 575, 50
WARMUPS, REPEATS = 1, 3
CPU_SECONDS, WALL_SECONDS, MAX_RSS_MIB = 30, 45, 1024
ROW = "main article.product"
# Each field has one leaf node. Both text and attribute values are literal strings.
FIELDS = {
    "sku": ("a.detail", "data-sku"),
    "name": ("a.detail", None),
    "price": (".price", None),
    "availability": (".stock", None),
    "url": ("a.detail", "href"),
}


def catalog():
    names = ("Café & tea", '12" pan', "旅行 mug", "Filter <XL>", "Salt & pepper")
    for number in range(1, PRODUCTS + 1):
        cents = 99 + number * 173 % 20000
        yield {
            "sku": f"SKU-{number:05d}",
            "name": f"{names[number % len(names)]} #{number}",
            "price": f"${cents // 100}.{cents % 100:02d}",
            "availability": "In stock" if number % 7 else "Sold out",
            "url": f"https://catalog.invalid/products/{number}",
        }


def fixtures():
    truth = list(catalog())
    pages = []
    for start in range(0, len(truth), PAGE_SIZE):
        page = start // PAGE_SIZE + 1
        rows = truth[start : start + PAGE_SIZE]
        cards = "".join(
            f'<article class="product"><h2><a class="detail" data-sku="{r["sku"]}" '
            f'href="{r["url"]}">{escape(r["name"])}</a></h2>'
            f'<span class="price">{r["price"]}</span><span class="stock">{r["availability"]}</span></article>'
            for r in rows
        )
        link = f'<a rel="next" href="?page={page + 1}">Next</a>' if start + len(rows) < len(truth) else ""
        html = (
            f'<!doctype html><html><head><meta charset="utf-8"><title>Catalog {page}</title></head>'
            f'<body><aside><article class="product">Sponsored</article></aside>'
            f"<main>{cards}</main><nav>{link}</nav></body></html>"
        )
        pages.append((f"https://catalog.invalid/?page={page}", html, rows))
    return pages


def fingerprint(pages):
    return hashlib.sha256(json.dumps(pages, sort_keys=True).encode()).hexdigest()


def build_extractor(engine):
    css = {name: sel + (f"::attr({attr})" if attr else "::text") for name, (sel, attr) in FIELDS.items()}
    if engine.startswith("magic_scraper"):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from magic_scraper import __version__
        from magic_scraper.page_extract import extract_page, selectors

        selection = selectors(ROW, css, 'a[rel="next"]')

        def extract(url, html):
            page = extract_page(
                html, url, {"content-type": "text/html"}, selection, fast_css=engine.endswith("_fast_css")
            )
            if engine.endswith("_fast_css") and not page.fast_css:
                raise ValueError("Unsupported fast CSS fixture")
            if page.method != "css":
                raise ValueError(f"Unexpected extraction method {page.method}")
            return page.sections["records"]

        return extract, {
            "magic_scraper": __version__,
            "beautifulsoup4": version("beautifulsoup4"),
            "soupsieve": version("soupsieve"),
        }

    if engine == "scrapy":
        from scrapy.http import HtmlResponse

        def extract(url, html):
            response = HtmlResponse(url, body=html, encoding="utf-8")
            return [{name: card.css(expr).get() for name, expr in css.items()} for card in response.css(ROW)]

        return extract, {"scrapy": version("scrapy"), "parsel": version("parsel")}

    from crawl4ai import JsonCssExtractionStrategy

    schema = [
        {
            "name": name,
            "selector": sel,
            **({"type": "attribute", "attribute": attr} if attr else {"type": "text"}),
        }
        for name, (sel, attr) in FIELDS.items()
    ]
    strategy = JsonCssExtractionStrategy({"name": "Catalog", "baseSelector": ROW, "fields": schema})
    return strategy.extract, {
        "crawl4ai": version("crawl4ai"),
        "beautifulsoup4": version("beautifulsoup4"),
        "soupsieve": version("soupsieve"),
    }


def score(pages, predictions):
    # Per-page multisets penalize duplicated, misplaced and missing rows without depending on order.
    def counts(rows):
        return Counter(tuple(sorted(row.items())) for row in rows)

    returned = matched = exact_pages = 0
    for (_, _, expected), actual in zip(pages, predictions, strict=True):
        truth, found = counts(expected), counts(actual)
        returned += len(actual)
        matched += (truth & found).total()
        exact_pages += truth == found
    return dict(rows=returned, exact_rows=matched, exact_pages=exact_pages)


def peak_rss_mib():
    size = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return size / (1024**2 if sys.platform == "darwin" else 1024)


def worker(engine):
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))
    resource.setrlimit(resource.RLIMIT_FSIZE, (16 << 20, 16 << 20))

    requests = 0

    def offline(event, args):
        nonlocal requests
        if event == "socket.bind":
            # urllib3 probes IPv6 support at import. No listening sockets are needed.
            raise OSError("Offline benchmark")
        if event in {
            "socket.connect",
            "socket.sendto",
            "socket.getaddrinfo",
            "socket.gethostbyname",
            "socket.gethostbyaddr",
            "socket.sendmsg",
        }:
            requests += 1
            raise OSError("Offline benchmark")

    sys.addaudithook(offline)
    pages = fixtures()
    extract, versions = build_extractor(engine)
    versions.update(python=platform.python_version(), lxml=version("lxml"))
    samples = []
    for index in range(-WARMUPS, REPEATS):
        start = perf_counter_ns()
        predictions = [extract(url, html) for url, html, _ in pages]
        elapsed = perf_counter_ns() - start
        metrics = score(pages, predictions)
        del predictions
        if peak_rss_mib() > MAX_RSS_MIB:
            raise MemoryError("Worker exceeded peak RSS budget")
        if index >= 0:
            samples.append(dict(ns=elapsed, **metrics))
    if requests:
        raise RuntimeError(f"Blocked {requests} outbound network attempts")
    return dict(
        versions=versions,
        fixture_sha256=fingerprint(pages),
        peak_rss_mib=peak_rss_mib(),
        requests=requests,
        samples=samples,
    )


def isolated_run(python, engine, digest):
    with TemporaryDirectory(prefix="compare-") as home:
        env = dict(
            HOME=home,
            TMPDIR=home,
            XDG_CACHE_HOME=home,
            CRAWL4_AI_BASE_DIRECTORY=home,
            PATH="/usr/bin:/bin",
            PYTHONHASHSEED="0",
            DO_NOT_TRACK="1",
            HF_HUB_OFFLINE="1",
            LITELLM_LOCAL_MODEL_COST_MAP="True",
            OPENBLAS_NUM_THREADS="1",
            OMP_NUM_THREADS="1",
        )
        proc = subprocess.run(
            [python, "-Bs", Path(__file__).resolve(), "--worker", engine],
            env=env,
            cwd=home,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=WALL_SECONDS,
        )
        if proc.returncode:
            raise RuntimeError(f"exit {proc.returncode}: {proc.stderr[-1000:]}")
        result = json.loads(proc.stdout)
        if result.pop("fixture_sha256") != digest:
            raise ValueError("Worker fixture mismatch")
        return result


def summarize(runs, page_count):
    samples = [sample for run in runs for sample in run["samples"]]
    returned = sum(s["rows"] for s in samples)
    matched = sum(s["exact_rows"] for s in samples)
    expected = PRODUCTS * len(samples)
    return {
        "versions": runs[0]["versions"],
        "requests": sum(run["requests"] for run in runs),
        "passes": len(samples),
        "expected_rows": expected,
        "returned_rows": returned,
        "exact_rows": matched,
        "false_positives": returned - matched,
        "false_negatives": expected - matched,
        "precision": matched / returned if returned else 0.0,
        "recall": matched / expected,
        "f1": 2 * matched / (returned + expected),
        "exact_pages": sum(s["exact_pages"] for s in samples),
        "median_pages_per_s": median(page_count * 1e9 / s["ns"] for s in samples),
        "median_rows_per_s": median(s["rows"] * 1e9 / s["ns"] for s in samples),
        "median_exact_rows_per_s": median(s["exact_rows"] * 1e9 / s["ns"] for s in samples),
        "peak_rss_mib": max(run["peak_rss_mib"] for run in runs),
    }


def compare(competitor_python):
    pages = fixtures()
    digest = fingerprint(pages)
    orders = [ENGINES[i:] + ENGINES[:i] for i in range(len(ENGINES))]
    runs = {name: [] for name in ENGINES}
    errors = []
    for index, order in enumerate(orders, 1):
        for engine in order:
            python = sys.executable if engine.startswith("magic_scraper") else competitor_python
            try:
                result = isolated_run(python, engine, digest)
                runs[engine].append(dict(round=index, **result))
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired, KeyError) as exc:
                errors.append(dict(round=index, engine=engine, error=str(exc)))

    return {
        "benchmark_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "scope": "Static HTML to CSS rows only. Includes native page parsing and response construction. "
        "Excludes startup, selector setup, scoring and pagination traversal. Default Magic also analyzes page metadata. The opt-in fast_css mode extracts rows and pagination.",
        "scoring": "Exact per-page row multisets across timed passes. Peak RSS includes imports and fixtures.",
        "requests": "Workers block socket connections and DNS. Any outbound attempt fails the worker.",
        "host": [platform.system(), platform.release(), platform.machine()],
        "fixture": dict(
            sha256=digest, pages=len(pages), rows=PRODUCTS, page_size=PAGE_SIZE, row=ROW, fields=FIELDS
        ),
        "schedule": dict(
            sequential_rounds=orders, warmups_per_worker=WARMUPS, timed_passes_per_worker=REPEATS
        ),
        "limits": dict(
            cpu_seconds=CPU_SECONDS, wall_seconds=WALL_SECONDS, rss_mib_checked_after_pass=MAX_RSS_MIB
        ),
        "summary": {k: summarize(v, len(pages)) for k, v in runs.items() if len(v) == len(orders)},
        "runs": runs,
        "errors": errors,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--competitor-python",
        type=Path,
        default=Path(sys.executable),
        help="Python with Scrapy and Crawl4AI installed",
    )
    parser.add_argument("--worker", choices=ENGINES, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        with redirect_stdout(sys.stderr):
            data = worker(args.worker)
        print(json.dumps(data))
    else:
        report = compare(args.competitor_python.absolute())
        print(json.dumps(report, indent=2))
        sys.exit(
            int(
                bool(report["errors"])
                or any(s["false_positives"] or s["false_negatives"] for s in report["summary"].values())
            )
        )
