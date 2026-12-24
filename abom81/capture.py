"""
Live CDP network capture — render once, discover the API, then scrape it fast.
=============================================================================
A JS-heavy page fetches its data from a JSON API behind the scenes. Instead of
scraping the rendered DOM (slow, brittle), open the page in a real browser, watch
every XHR/fetch over the Chrome DevTools Protocol, and recover the actual endpoints
+ their request shapes + a sample response. You then replay those endpoints over
plain HTTP at full speed — no browser, no selectors, structured JSON.

This turns almost any SPA into an API scrape after a single render. It also finds
paginated/parameterised endpoints the static JS scan (`pagination.scan_js_...`)
can't see because they only exist at runtime.

Requires the `browsers` extra (patchright/Camoufox). Deterministic post-processing.
No LLM.
"""

from __future__ import annotations

from abom81 import errors
from abom81.util import load_json, extract_records

_DATA_CT = ("application/json", "application/graphql", "text/json", "+json")
_SKIP_EXT = (".js", ".css", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".woff",
             ".woff2", ".ico", ".mp4", ".webp", ".map")


def _looks_like_data(url: str, content_type: str) -> bool:
    u = url.lower()
    if any(u.split("?")[0].endswith(e) for e in _SKIP_EXT):
        return False
    if any(t in (content_type or "").lower() for t in _DATA_CT):
        return True
    return any(m in u for m in ("/api/", "/graphql", "/v1/", "/v2/", "/rest/",
                                "/resource/", "query?", "featureserver", ".json"))


async def _run_actions(page, actions, log):
    """Drive the page so it fires the data XHR a static render never triggers.
    Each step is a small dict; unknown/failed steps are logged, not fatal."""
    for step in actions or []:
        if not isinstance(step, dict):
            continue
        try:
            if "click" in step:
                await page.click(step["click"], timeout=step.get("timeout", 8000))
                log(f"click {step['click']}")
            elif "fill" in step:
                await page.fill(step["fill"], str(step.get("value", "")), timeout=8000)
                log(f"fill {step['fill']}")
            elif "select" in step:                          # native <select>
                await page.select_option(step["select"], step.get("value"))
                log(f"select {step['select']}")
            elif "press" in step:
                await page.keyboard.press(step["press"])
                log(f"press {step['press']}")
            elif "eval" in step:                            # run in-page JS (Kendo etc.)
                await page.evaluate(step["eval"])
                log("eval")
            elif "wait_for" in step:
                await page.wait_for_selector(step["wait_for"], timeout=step.get("timeout", 15000))
                log(f"wait_for {step['wait_for']}")
            elif "scroll" in step:
                await page.mouse.wheel(0, int(step.get("scroll", 1200)))
            wait = step.get("wait") or step.get("wait_ms")
            if wait:
                await page.wait_for_timeout(int(wait))
        except Exception as e:
            log(f"step {list(step)[0]} FAILED: {str(e)[:60]}")


def _on_response_collector(responses):
    def on_response(resp):
        try:
            if resp.request.resource_type in ("image", "media", "font", "stylesheet", "script"):
                return
            if _looks_like_data(resp.url, resp.headers.get("content-type", "")):
                responses.append(resp)
        except Exception:
            pass
    return on_response


def _on_request_collector(requests):
    def on_request(req):
        try:
            if req.resource_type in ("image", "media", "font", "stylesheet", "script"):
                return
            # a POST (or data-looking) request is worth recording even if its
            # response never completes (huge/slow query) — we still get the body.
            if req.method == "POST" or _looks_like_data(req.url, ""):
                requests.append({"url": req.url, "method": req.method,
                                 "post_data": req.post_data,
                                 "content_type": req.headers.get("content-type", "")})
        except Exception:
            pass
    return on_request


async def _assemble(responses, requests) -> dict:
    """Merge completed responses (with bodies/records) and fired requests (which may
    still be pending) into one de-duped {key: record}. A request whose response never
    arrived still contributes its replayable post_body."""
    captured: dict[str, dict] = {}
    for resp in responses:
        try:
            req = resp.request
            key = f"{req.method} {resp.url.split('?')[0]}"
            if key in captured:
                continue
            body = await resp.text()
            captured[key] = {
                "url": resp.url, "method": req.method, "status": resp.status,
                "content_type": resp.headers.get("content-type", ""),
                "request_content_type": req.headers.get("content-type", ""),
                "post_body": (req.post_data or "")[:8000] or None,   # full → replayable
                "query_example": resp.url.split("?", 1)[1][:400] if "?" in resp.url else None,
                "_body": body,
            }
        except Exception:
            continue
    # requests whose response never completed (huge/pending) still give a body
    for r in requests:
        try:
            key = f"{r['method']} {r['url'].split('?')[0]}"
            if key in captured or not r.get("post_data"):
                continue
            captured[key] = {
                "url": r["url"], "method": r["method"], "status": None,
                "content_type": "", "request_content_type": r.get("content_type", ""),
                "post_body": (r["post_data"] or "")[:8000] or None,
                "query_example": r["url"].split("?", 1)[1][:400] if "?" in r["url"] else None,
                "response_pending": True, "_body": "",
            }
        except Exception:
            continue
    return captured


async def _drive_camoufox(url, wait_ms, actions, proxy, steps_log):
    """Firefox (Camoufox) capture path — its page.evaluate runs in the main world,
    so `actions` with in-page JS (`eval`, jQuery/Kendo) actually work."""
    from camoufox.async_api import AsyncCamoufox
    responses, requests = [], []
    opts = {"headless": True, "humanize": 1.5}
    if proxy:
        from abom81.stealth import _proxy_dict
        opts["proxy"] = _proxy_dict(proxy)
        opts["geoip"] = True
    async with AsyncCamoufox(**opts) as browser:
        page = await (await browser.new_context(no_viewport=True)).new_page()
        page.on("response", _on_response_collector(responses))
        page.on("request", _on_request_collector(requests))
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception:
            pass
        await page.wait_for_timeout(2000)
        await _run_actions(page, actions, steps_log.append)
        await page.wait_for_timeout(wait_ms)
        return await _assemble(responses, requests)


async def _drive_patchright(url, scroll, wait_ms, proxy):
    """Chromium (patchright) capture path — fast passive XHR capture (no page-JS eval)."""
    from patchright.async_api import async_playwright
    responses, requests = [], []
    async with async_playwright() as p:
        launch = {"headless": True}
        if proxy:
            launch["proxy"] = {"server": proxy}
        browser = await p.chromium.launch(**launch)
        page = await (await browser.new_context()).new_page()
        page.on("response", _on_response_collector(responses))
        page.on("request", _on_request_collector(requests))
        try:
            await page.goto(url, wait_until="networkidle", timeout=max(wait_ms + 20000, 45000))
        except Exception:
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        if scroll:
            for _ in range(3):
                await page.mouse.wheel(0, 1200)
                await page.wait_for_timeout(600)
        await page.wait_for_timeout(wait_ms)
        captured = await _assemble(responses, requests)
        await browser.close()
        return captured


async def capture_apis(url: str, scroll: bool = True, wait_ms: int = 4000,
                       proxy: str = "", max_endpoints: int = 40,
                       actions: list = None) -> dict:
    """
    Load `url` in a stealth browser and capture the JSON/XHR APIs it calls. Pass
    `actions` — a list of interaction steps — to drive a form/SPA so it fires the
    data request a passive render never triggers (the fix for Kendo/ASP.NET grids,
    "search"-gated results, etc.). Each step is a dict, run in order:
        {"click": sel} · {"fill": sel, "value": v} · {"select": sel, "value": v}
        {"press": key} · {"eval": "js"} · {"wait_for": sel} · {"scroll": px}
        {"wait": ms}  (any step may carry a trailing "wait")

    With `actions` the capture runs in Camoufox (Firefox) so in-page JS (`eval`,
    jQuery/Kendo) works; passive capture uses patchright (Chromium). Returns
    {ok, endpoints:[{url, method, status, content_type, is_data, record_count,
    sample_keys, post_body, request_content_type}], best, steps} — ranked by how
    record-like the response is. `post_body` is the FULL request body so you can
    replay `best` verbatim over plain HTTP.
    """
    steps_log: list = []
    try:
        if actions:
            captured = await _drive_camoufox(url, wait_ms, actions, proxy, steps_log)
        else:
            captured = await _drive_patchright(url, scroll, wait_ms, proxy)
    except Exception as e:
        return {**errors.from_exception(e, url=url, note="browsers extra not installed"),
                "endpoints": [], "steps": steps_log}

    # Rank: parse each body, count records; data-bearing endpoints first.
    endpoints = []
    for key, e in captured.items():
        body = e.pop("_body", "")
        recs = extract_records(load_json(body)) if body else None
        n = len(recs) if recs is not None else 0
        sample = list(recs[0].keys())[:12] if (recs and isinstance(recs[0], dict)) else []
        endpoints.append({**e, "is_data": n > 0, "record_count": n, "sample_keys": sample})
    endpoints.sort(key=lambda x: (x["is_data"], x["record_count"]), reverse=True)
    endpoints = endpoints[:max_endpoints]
    best = next((e for e in endpoints if e["is_data"]), None)
    return {"ok": True, "url": url, "endpoint_count": len(endpoints),
            "endpoints": endpoints, "best": best, "steps": steps_log,
            "note": ("Replay `best` over HTTP — same method/url/post_body — via "
                     "pull(mode=paginate) or a direct request, for a fast structured "
                     "pull." if best else
                     ("No JSON API observed. If the data loads after a search/submit, "
                      "pass `actions` to drive the form; otherwise the page may render "
                      "server-side — use extract(mode=embedded|selectorless)."))}
