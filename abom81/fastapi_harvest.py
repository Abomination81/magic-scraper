"""
Parallel API harvester — max-throughput pulls from Socrata & generic REST.
=========================================================================
Sequential offset pagination is slow: request page, wait, request next. But once
you know the TOTAL count, every offset page is independent — fetch them all
CONCURRENTLY over an HTTP/2 connection pool. For a 2M-row Socrata dataset at
50k/page that's 40 requests fired in parallel instead of 40 round-trips in series.

Socrata specifics exploited:
  • $select=count(*)         → exact total up front (plan all pages)
  • $limit up to the probed max (often 50k-100k) → fewest pages
  • $order=:id               → STABLE pagination (offset without $order can skip/dup)
  • $select to trim columns  → smaller payloads
  • bounded concurrency + retry so we max throughput without tripping rate limits

Generic REST: same idea for any offset/page API once total or page size is known.
Deterministic. No LLM.
"""

from __future__ import annotations

import asyncio
from urllib.parse import urlparse, parse_qs

import httpx
from abom81 import cost as _cost

from abom81 import errors
from abom81.util import load_json, extract_records, json_headers


def _rows(text):
    """Parse a JSON response and pull out its record list ([] if none)."""
    return extract_records(load_json(text)) or []


async def harvest_socrata(url: str, page_size: int = 50000, concurrency: int = 8,
                          select: str = "", where: str = "", order: str = ":id",
                          max_records: int = 0) -> dict:
    """
    Fully parallel Socrata pull. Gets the total via count(*), then fetches all
    offset pages concurrently. Returns { records, n, pages, total, elapsed_sec }.
    """
    import time
    base = url.split("?")[0]
    headers = json_headers()
    common = {}
    if where:
        common["$where"] = where
    if select:
        common["$select"] = select

    started = time.time()
    fetch_errors: list[dict] = []
    limits = httpx.Limits(max_connections=concurrency * 2, max_keepalive_connections=concurrency * 2)
    async with httpx.AsyncClient(http2=True, headers=headers, timeout=120,
                                 follow_redirects=True, limits=limits) as c:
        # 1. total count
        total = None
        try:
            cr = await c.get(base, params={**({"$where": where} if where else {}), "$select": "count(*)"})
            _cost.current().add_http(1)
            if cr.status_code >= 400:
                if cr.status_code in (401, 403):
                    return errors.error("blocked", f"count(*) returned HTTP {cr.status_code}",
                                        url=base, status=cr.status_code)
                fetch_errors.append({"stage": "count", "status": cr.status_code})
            else:
                cd = _rows(cr.text)
                if cd:
                    v = next(iter(cd[0].values()))
                    total = int(v) if str(v).isdigit() else None
        except Exception as e:
            fetch_errors.append({"stage": "count", **errors.from_exception(e)["error"]})
        if max_records:
            total = max_records if total is None else min(total, max_records)

        # 2. plan pages
        offsets = range(0, total, page_size) if total is not None else None

        sem = asyncio.Semaphore(concurrency)
        rows = []

        async def fetch(offset):
            async with sem:
                limit = min(page_size, total - offset) if total is not None else page_size
                params = {**common, "$limit": limit, "$offset": offset, "$order": order}
                last = None
                for attempt in range(4):
                    try:
                        r = await c.get(base, params=params)
                        _cost.current().add_http(1)
                        if r.status_code in (429, 503):
                            last = {"offset": offset, "status": r.status_code}
                            await asyncio.sleep(1.5 * (attempt + 1))
                            continue
                        if r.status_code >= 400:
                            fetch_errors.append({"offset": offset, "status": r.status_code})
                            return []
                        return _rows(r.text)
                    except Exception as e:
                        last = {"offset": offset, **errors.from_exception(e)["error"]}
                        await asyncio.sleep(1.0 * (attempt + 1))
                if last:
                    fetch_errors.append(last)
                return []

        if offsets is not None:
            batches = await asyncio.gather(*[fetch(o) for o in offsets])
            for b in batches:
                rows.extend(b)
        else:
            offset = 0
            while True:
                b = await fetch(offset)
                if not b:
                    break
                rows.extend(b)
                if len(b) < page_size or (max_records and len(rows) >= max_records):
                    break
                offset += page_size

    if max_records:
        rows = rows[:max_records]
    elapsed = round(time.time() - started, 2)
    # Total failure with nothing to show → structured error, not a silent empty.
    if not rows and fetch_errors:
        kinds = {e.get("kind") or f"http_{e.get('status')}" for e in fetch_errors}
        return errors.error("network" if "network" in kinds else "blocked",
                            f"harvest returned 0 rows; {len(fetch_errors)} request(s) failed",
                            url=base, failures=fetch_errors[:10], failure_kinds=sorted(kinds))
    return {"ok": True,
            "records": rows[:2000] if len(rows) > 2000 else rows,
            "n": len(rows), "total": total,
            "pages": len(offsets) if offsets is not None else None,
            "concurrency": concurrency, "page_size": page_size,
            "elapsed_sec": elapsed,
            "rows_per_sec": round(len(rows) / elapsed) if elapsed else None,
            "partial_failures": fetch_errors[:10] or None,
            "truncated_in_response": len(rows) > 2000}


async def harvest_rest(url: str, size_param: str, page_size: int, total: int = 0,
                       offset_param: str = "offset", page_mode: str = "offset",
                       concurrency: int = 8, max_records: int = 0) -> dict:
    """
    Parallel pull for a generic offset/page REST API once you know the page size
    (from the max-page-size prober) and ideally the total. Fetches all pages
    concurrently. `page_mode`: "offset" | "page".
    """
    import time
    base = url.split("?")[0]
    base_params = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    headers = json_headers()
    started = time.time()

    if not total:
        return {"error": "provide total (or use harvest_socrata for Socrata) — "
                "generic parallel needs the count to plan pages"}
    if max_records:
        total = min(total, max_records)

    pages = list(range(0, total, page_size))
    sem = asyncio.Semaphore(concurrency)
    rows = []
    limits = httpx.Limits(max_connections=concurrency * 2)
    async with httpx.AsyncClient(http2=True, headers=headers, timeout=120,
                                 follow_redirects=True, limits=limits) as c:
        async def fetch(i, off):
            async with sem:
                if page_mode == "page":
                    params = {**base_params, size_param: page_size, offset_param: i + 1}
                else:
                    params = {**base_params, size_param: page_size, offset_param: off}
                for attempt in range(4):
                    try:
                        r = await c.get(base, params=params)
                        _cost.current().add_http(1)
                        if r.status_code in (429, 503):
                            await asyncio.sleep(1.5 * (attempt + 1))
                            continue
                        return _rows(r.text)
                    except Exception:
                        await asyncio.sleep(1.0)
                return []
        batches = await asyncio.gather(*[fetch(i, o) for i, o in enumerate(pages)])
        for b in batches:
            rows.extend(b)

    if max_records:
        rows = rows[:max_records]
    elapsed = round(time.time() - started, 2)
    return {"n": len(rows), "total": total, "pages": len(pages),
            "elapsed_sec": elapsed, "rows_per_sec": round(len(rows) / elapsed) if elapsed else None,
            "records": rows[:2000], "truncated_in_response": len(rows) > 2000}
