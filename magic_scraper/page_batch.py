"""Bounded detail-page extraction with a shared result and explicit source ranges."""

from __future__ import annotations

import asyncio
from collections import Counter
import json
from urllib.parse import unquote, urlsplit

from . import captcha
from .acquisition_diagnosis import denial_stage
from .batch_runtimes import BatchRuntimes
from .keychain_results import brief, load_index, run_path, save_index, start_run, write_sections, checked_file
from .models import DiscoveryRequest
from .page_extract import selectors
from .page_scrape import scrape_pages, preview
from .page_sniper import parse_want_schema, populated
from .urls import normalize_url, safe_url
from .recipes import pointer


def detail_urls(urls, from_run, link_contains, offset, limit, allowed_hosts, link_field="", link_path=""):
    if bool(urls) == bool(from_run):
        raise ValueError("Supply either explicit urls or a scrape run_id in from_run")
    if not 1 <= limit <= 25 or offset < 0 or len(urls) > 100:
        raise ValueError("Supply up to 100 URLs, nonnegative offset and limit 1–25")
    if urls:
        if link_field or link_path:
            raise ValueError("link_field and link_path require a saved scrape run")
        selected = [normalize_url(url) for url in urls]
    else:
        index = load_index(run_path(from_run))
        section = "records" if link_field else "links"
        if (
            section not in index["sections"]
            or ("url" not in index and not (allowed_hosts and "sources" in index["sections"]))
            or not (link_contains or link_field or link_path)
        ):
            raise ValueError("Use a scrape run with link_contains for anchors or link_field for records")
        if len(link_field) > 256:
            raise ValueError("Use a field or JSON Pointer up to 256 characters")
        if link_path and (not link_path.startswith("/") or len(link_path) > 1024):
            raise ValueError("Use a link_path like /companies/*")
        pattern = link_path.strip("/").split("/")
        hosts = {urlsplit(index.get("url", "")).netloc, *[h.lower() for h in allowed_hosts]}
        selected = []
        source = checked_file(run_path(from_run), index["sections"][section])
        with source.open("rb") as stream:
            for line in stream:
                item = json.loads(line)
                if not isinstance(item, dict):
                    continue
                if link_field:
                    value = item.get(link_field)
                    if link_field.startswith("/") and link_field not in item:
                        value = pointer(item, link_field, None)
                elif item.get("kind") == "a":
                    value = item.get("url")
                else:
                    continue
                if not isinstance(value, str) or not value or len(value) > 8000:
                    continue
                try:
                    # Require absolute URLs from records so arbitrary labels cannot become paths.
                    url = normalize_url(value)
                except ValueError:
                    continue
                parts = urlsplit(url)
                if link_path:
                    segments = parts.path.strip("/").split("/")
                    if len(segments) != len(pattern) or any(
                        p != v and not (p == "*" and v) for p, v in zip(pattern, segments)
                    ):
                        continue
                if link_contains in url and parts.netloc in hosts and "[REDACTED]" not in unquote(url):
                    selected.append(url)
    unique = list(dict.fromkeys(selected))
    end = offset + limit
    info = dict(matched=len(selected), unique=len(unique), offset=offset)
    if end < len(unique):
        info["next_offset"] = end
    return unique[offset:end], info


def pending_urls(run_id, offset, limit, host, transient_only=False):
    if not 1 <= limit <= 25 or offset < 0:
        raise ValueError("Use a nonnegative offset and a limit of 1 to 25")
    root = run_path(run_id)
    index = load_index(root)
    receipt = index["sections"].get("pending")
    if not receipt or "sources" not in index["sections"]:
        raise ValueError("Use a scrape_batch run with pending requests")
    file = checked_file(root, receipt)
    items = [json.loads(line) for line in file.read_text(encoding="utf-8").splitlines()]
    values = [
        normalize_url(item["url"]) for item in items if not transient_only or item.get("transient") is True
    ]
    if host:
        values = [url for url in values if urlsplit(url).netloc == host.lower()]
    stats = dict(matched=len(values), unique=len(values), offset=offset, retried_from=run_id)
    if offset + limit < len(values):
        stats["next_offset"] = offset + limit
    return values[offset : offset + limit], stats


async def batch(
    urls,
    from_run,
    link_contains,
    offset,
    limit,
    row,
    fields,
    render,
    allowed_hosts,
    allow_private,
    access_profile,
    link_field="",
    link_path="",
    retry_from="",
    retry_host="",
    *,
    want=None,
    timeout=8,
    capture_replay=False,
    retry_transient_only=False,
):
    if capture_replay and access_profile:
        raise ValueError("capture_replay cannot be combined with access_profile")
    selectors(row, fields, "")
    wanted = parse_want_schema(want)
    force_render = render == "always"
    if retry_transient_only and not retry_from:
        raise ValueError("retry_transient_only requires retry_from")
    if retry_host and not retry_from:
        raise ValueError("retry_host requires retry_from")
    if retry_from:
        if urls or from_run or link_field or link_path or link_contains:
            raise ValueError("Use retry_from separately from new URLs and listing filters")
        targets, stats = await asyncio.to_thread(
            pending_urls, retry_from, offset, limit, retry_host, retry_transient_only
        )
    else:
        targets, stats = await asyncio.to_thread(
            detail_urls, urls, from_run, link_contains, offset, limit, allowed_hosts, link_field, link_path
        )
    if not targets:
        return {"status": "no_match", **stats}
    requests = [
        DiscoveryRequest(
            url=url,
            allowed_hosts=allowed_hosts,
            access_profile=access_profile or None,
            allow_private=allow_private,
            max_pages=1,
            max_requests=150 if force_render else 40,
            max_response_bytes=12_000_000 if render != "off" else 2_000_000,
            max_total_bytes=40_000_000 if force_render else 16_000_000 if render == "auto" else 4_000_000,
            timeout=timeout,
            browser="auto" if force_render else render,
        )
        for url in targets
    ]
    pool = BatchRuntimes() if force_render and not access_profile and len(targets) > 1 else None
    throttle = asyncio.Semaphore(3)
    locks, holds = {}, {}
    results = [{"url": safe_url(url), "status": "failed", "stop": "batch_timeout"} for url in targets]

    options = dict(row=row, fields=fields, want=want, force_render=force_render)
    if capture_replay:
        options["capture_replay"] = True

    async def read_one(i, request):
        host = urlsplit(request.url).netloc
        group = access_profile or host
        async with locks.setdefault(group, asyncio.Lock()), throttle:
            if host in holds:
                results[i]["stop"] = holds[host]
                results[i]["deferred"] = True
                return
            try:
                if pool is None:
                    result = await scrape_pages(request, **options)
                else:
                    async with pool.job() as job:
                        result = await scrape_pages(request, browser_factory=job.lease, **options)
                        job.reusable = result["status"] != "failed"
            except (OSError, ValueError) as exc:
                results[i]["stop"] = type(exc).__name__
                return
            if result["stop"] in ("rate_limited", "challenge"):
                holds[host] = result["stop"]
            results[i] = {"url": safe_url(request.url), **result}
            if not retry_from and result.get("acquisition_failure", {}).get("transient"):
                results[i]["transient"] = True
            if result.get("url") and result["url"] != safe_url(request.url):
                results[i]["requested_url"] = safe_url(request.url)

    tasks = []
    try:
        async with captcha.time_limit(90 if force_render else 45):
            tasks = [asyncio.create_task(read_one(i, req)) for i, req in enumerate(requests)]
            await asyncio.gather(*tasks)
    except TimeoutError:
        pass
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            if pool is not None:
                await pool.close()
    return await asyncio.to_thread(merge, results, stats, wanted or fields)


def merge(results, stats, fields):
    sources, records, text, links = [], [], [], []
    states = Counter()
    for result in results:
        source = {
            k: result[k]
            for k in (
                "url",
                "requested_url",
                "run_id",
                "status",
                "stop",
                "warnings",
                "requests",
                "title",
                "engine",
                "rendering",
                "errors",
                "deferred",
                "recovery",
                "continuation",
                "replay",
                "product_hold",
                "transient",
                "acquisition_failure",
            )
            if k in result
        }
        if scope := result.get("sniper", {}).get("offer_scope"):
            source["offer_scope"] = scope
        receipts = {}
        if result.get("run_id"):
            path = run_path(result["run_id"])
            receipts = load_index(path)["sections"]
        for name, output in (("records", records), ("text", text), ("links", links)):
            if name in receipts:
                receipt = receipts[name]
                with checked_file(path, receipt).open("rb") as stream:
                    source[name] = {"offset": len(output), "rows": receipt["rows"]}
                    for line in stream:
                        item = json.loads(line)
                        if name == "links":
                            item.update(source_url=result["url"], source_run_id=result["run_id"])
                        output.append(item)
        if fields:
            span = source.get("records", {})
            rows = records[span["offset"] :] if span else []
            source["missing_fields"] = [
                key for key in fields if not rows or any(not populated(row.get(key)) for row in rows)
            ]
        states[result["status"]] += 1
        sources.append(source)
    status = "ok" if states["ok"] == len(results) and "next_offset" not in stats else "partial"
    if not (records or text or links):
        status = "no_match" if any("run_id" in s for s in sources) else "failed"
    summary = dict(
        status=status,
        **stats,
        states=dict(states),
        processed=len(sources),
        requests=sum(s.get("requests", 0) for s in sources),
        whole_site_complete=False,
    )
    diagnoses = [
        f["diagnosis"] for s in sources if (f := s.get("acquisition_failure")) and f.get("diagnosis")
    ]
    if diagnoses:
        denials = Counter(stage for item in diagnoses if (stage := denial_stage(item)))
        summary["acquisition_issues"] = {
            "problems": dict(Counter(item["problem"] for item in diagnoses)),
            "responsibility": dict(Counter(item["responsibility"] for item in diagnoses)),
            "verification_stops": sum(item["verification"] for item in diagnoses),
            "access_denials": sum(denials.values()),
            "denials_by_stage": dict(denials),
        }
    held = sum(s.get("product_hold", {}).get("rows", 0) for s in sources)
    if held:
        summary["product_hold"] = {"rows": held, "section": "sources", "reason": "product_review_required"}
        summary["status"] = "partial"
    if any("replay" in source for source in sources):
        summary["replay"] = dict(
            status="batch",
            sources=len(sources),
            captured=sum(s.get("replay", {}).get("status") == "saved" for s in sources),
        )
    if len({urlsplit(r["url"]).netloc for r in results}) == 1:
        summary["url"] = results[0]["url"]
    if fields:
        summary["populated"] = {key: sum(populated(row.get(key)) for row in records) for key in fields}
        summary["sources_with_all_fields"] = sum(not s["missing_fields"] for s in sources)
        summary["sources_with_records"] = sum(bool(s.get("records", {}).get("rows")) for s in sources)
    pending = [
        {
            "url": s["url"],
            "reason": s["stop"],
            "deferred": s.get("deferred", False),
            "transient": s.get("transient", False),
        }
        for s in sources
        if s["status"] == "failed"
        and (
            s.get("stop")
            in {
                "challenge",
                "authentication_required",
                "rate_limited",
                "network_error",
                "batch_timeout",
                "server_error",
                "time_limit",
                "robots_unavailable",
            }
            or (s.get("stop") == "address_rejected" and s.get("transient"))
        )
        and "[REDACTED]" not in unquote(s["url"])
    ]
    if pending:
        summary["pending_count"] = len(pending)
        summary["transient_count"] = sum(p["transient"] for p in pending)
        summary["pending_hosts"] = dict(Counter(urlsplit(s["url"]).netloc for s in pending))
        summary["hint"] = (
            "Read pending. After verification or cooldown, pass this run ID in retry_from with the same fields and authorized access settings."
        )
    path = start_run()
    receipts = write_sections(
        path, {"sources": sources, "records": records, "text": text, "links": links, "pending": pending}
    )
    result = brief(save_index(path, summary, receipts))
    result["preview"] = preview(records or text, 5)
    return result
