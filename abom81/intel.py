"""
Intel normalization — turn raw extension/recon payloads into memory updates.
============================================================================
One place that understands the Chrome extension's payload shape and the recon
output, and folds either into a SiteMemory. Used by the ingest bridge and the
MCP `ingest_intel` tool so both paths behave identically.

Deterministic. No LLM.
"""

from __future__ import annotations

from abom81.memory import MemoryStore, SiteMemory


# Cookie names that indicate an authenticated session (→ requires_auth)
_SESSION_COOKIE_HINTS = ("session", "sess", "auth", "token", "jwt", "sid",
                         ".aspnet", "phpsessid", "jsessionid", "connect.sid")


def normalize_extension_payload(payload: dict) -> dict:
    """
    Convert the Chrome extension's raw payload into a clean intel dict that
    both drift.detect_drift and merge_intel understand.
    """
    domain = (payload.get("domain") or "").strip().lower()

    # API endpoints (extension sends list of {url, method, ...})
    apis = []
    for ep in payload.get("api_endpoints", []):
        url = ep.get("url") if isinstance(ep, dict) else ep
        if url:
            apis.append({"url": url,
                         "method": (ep.get("method") if isinstance(ep, dict) else "GET") or "GET",
                         "params": {}})

    # Data fields from table headers + form inputs
    fields: list[str] = []
    for table in payload.get("tables", []):
        for h in table.get("headers", []):
            if h and h.strip():
                fields.append(h.strip())
    for form in payload.get("forms", []):
        for inp in form.get("inputs", []):
            name = inp.get("name", "") if isinstance(inp, dict) else ""
            itype = inp.get("type", "") if isinstance(inp, dict) else ""
            if itype in ("hidden", "submit", "button", "reset"):
                continue
            if name and len(name) > 1 and not any(
                x in name.lower() for x in ("viewstate", "eventvalidation", "csrf", "token", "__")):
                fields.append(name)

    # Selectors harvested from tables (extension provides unique selectors)
    selectors = {}
    for table in payload.get("tables", []):
        sel = table.get("selector")
        if sel and "table" not in selectors:
            selectors["table"] = sel

    # Anti-bot / captcha from signals
    anti_bot, captcha = _classify_protection(payload.get("anti_bot_signals", []))

    # Platform from tech stack + url
    platform = _infer_platform(payload.get("url", ""), payload.get("tech_stack", []))

    # Cookies → auth detection
    cookies = payload.get("cookies", [])
    session_cookies = [c.get("name", "") for c in cookies
                       if any(h in (c.get("name", "").lower()) for h in _SESSION_COOKIE_HINTS)]

    # Websockets
    ws = [u for u in payload.get("websocket_urls", []) if u]

    # --- Deep capture (CDP): real response schemas, WS frames, request bodies ---
    api_schemas = {}
    for r in payload.get("api_responses", []):
        url = (r.get("url") or r.get("full_url") or "").split("?")[0]
        if not url:
            continue
        f = r.get("fields", [])
        # keep the richest observation per endpoint
        if url not in api_schemas or len(f) > len(api_schemas[url].get("fields", [])):
            api_schemas[url] = {
                "fields": f,
                "container": r.get("rowShape", ""),
                "method": r.get("method", "GET"),
                "status": r.get("status"),
                "content_type": r.get("contentType", ""),
                "sample": (r.get("bodySample", "") or "")[:1500],
            }
        # deep-captured API URLs are high-confidence endpoints
        if not any((e.get("url") if isinstance(e, dict) else e) == url for e in apis):
            apis.append({"url": url, "method": r.get("method", "GET"), "params": {}})
        # response fields are real data fields
        fields.extend(f)

    ws_samples = []
    for m in payload.get("websocket_messages", []):
        if m.get("payload") or m.get("url"):
            ws_samples.append({
                "direction": m.get("direction", ""),
                "payload": (m.get("payload", "") or "")[:600],
                "fields": m.get("fields", []),
            })
        if m.get("url") and m["url"] not in ws:
            ws.append(m["url"])

    request_templates = []
    for rp in payload.get("request_payloads", []):
        if rp.get("url"):
            request_templates.append({
                "url": rp["url"].split("?")[0],
                "method": rp.get("method", "POST"),
                "content_type": rp.get("contentType", ""),
                "body": (rp.get("body", "") or "")[:1500],
            })

    # Downloads
    downloads = [d.get("url") if isinstance(d, dict) else d
                 for d in payload.get("download_links", [])]
    downloads = [d for d in downloads if d]
    has_pdfs = any(str(d).lower().split("?")[0].endswith(".pdf") for d in downloads)

    return {
        "domain": domain,
        "url": payload.get("url", ""),
        "reachable": True,
        "platform": platform,
        "anti_bot": anti_bot,
        "captcha_type": captcha,
        "api_endpoints": apis,
        "websocket_urls": ws,
        "has_websockets": bool(ws),
        "data_fields": list(dict.fromkeys(fields))[:150],
        "selectors": selectors,
        "download_links": downloads[:50],
        "has_downloads": bool(downloads),
        "has_pdfs": has_pdfs,
        "session_cookies": session_cookies,
        "requires_auth": bool(session_cookies),
        "pagination_type": (payload.get("pagination", {}) or {}).get("type", ""),
        "pagination_config": payload.get("pagination", {}) or {},
        "page_title": payload.get("page_title", ""),
        # deep capture
        "api_schemas": api_schemas,
        "ws_message_samples": ws_samples,
        "request_templates": request_templates,
    }


def merge_intel(store: MemoryStore, intel: dict) -> SiteMemory:
    """Fold a normalized intel dict into memory (create the site if needed)."""
    domain = intel["domain"]
    site = store.get_or_create_site(domain)

    if intel.get("url") and not site.url_pattern:
        site.url_pattern = intel["url"]

    for ep in intel.get("api_endpoints", []):
        url = ep.get("url") if isinstance(ep, dict) else ep
        if url and url not in site.api_endpoints:
            site.api_endpoints.append(url)

    for f in intel.get("data_fields", []):
        if f and f not in site.data_fields:
            site.data_fields.append(f)

    for url in intel.get("websocket_urls", []):
        if url and url not in site.websocket_urls:
            site.websocket_urls.append(url)
    if site.websocket_urls:
        site.has_websockets = True

    # Deep capture: real API response schemas keep the richest observation
    for url, schema in intel.get("api_schemas", {}).items():
        existing = site.api_schemas.get(url, {})
        if len(schema.get("fields", [])) >= len(existing.get("fields", [])):
            site.api_schemas[url] = schema
    if intel.get("ws_message_samples"):
        # keep a bounded rolling sample
        site.ws_message_samples = (site.ws_message_samples +
                                   intel["ws_message_samples"])[-40:]
    for tmpl in intel.get("request_templates", []):
        if not any(t.get("url") == tmpl["url"] and t.get("body") == tmpl["body"]
                   for t in site.request_templates):
            site.request_templates.append(tmpl)

    if intel.get("selectors"):
        site.known_selectors.update({k: v for k, v in intel["selectors"].items() if v})

    if intel.get("platform") and intel["platform"] != "unknown" and site.platform == "unknown":
        site.platform = intel["platform"]
    if intel.get("anti_bot") and intel["anti_bot"] not in ("none", ""):
        site.anti_bot = intel["anti_bot"]
    if intel.get("captcha_type") and intel["captcha_type"] not in ("none", ""):
        site.captcha_type = intel["captcha_type"]
    if intel.get("pagination_type"):
        site.pagination_type = intel["pagination_type"]
    if intel.get("pagination_config"):
        site.pagination_config = intel["pagination_config"]

    if intel.get("has_downloads"):
        site.has_downloads = True
        for url in intel.get("download_links", []):
            if url and url not in site.download_urls:
                site.download_urls.append(url)
    if intel.get("has_pdfs"):
        site.has_pdfs = True

    if intel.get("requires_auth"):
        site.requires_auth = True
        if intel.get("session_cookies"):
            site.auth_flow = {"session_cookies": intel["session_cookies"]}

    return site


def _classify_protection(signals: list[str]) -> tuple[str, str]:
    joined = " ".join(s.lower() for s in signals)
    anti_bot, captcha = "none", "none"
    if "cloudflare" in joined:
        anti_bot = "cloudflare"
    if "datadome" in joined:
        anti_bot = "datadome"
    if "perimeterx" in joined:
        anti_bot = "perimeterx"
    if "turnstile" in joined:
        captcha = "turnstile"
    elif "hcaptcha" in joined:
        captcha = "hcaptcha"
    elif "recaptcha" in joined:
        captcha = "recaptcha_v3" if ("v3" in joined or "enterprise" in joined) else "recaptcha_v2"
    return anti_bot, captcha


def _infer_platform(url: str, tech_stack: list[str]) -> str:
    u = url.lower()
    if "/resource/" in u and ".json" in u:
        return "socrata"
    if "/featureserver/" in u or "/mapserver/" in u:
        return "arcgis"
    blob = " ".join(t.lower() for t in tech_stack)
    for name in ("socrata", "arcgis", "asp.net", "aspnet", "wordpress", "drupal"):
        if name in blob:
            return "aspnet" if "asp" in name else name
    if "next.js" in blob or "react" in blob:
        return "react"
    if "angular" in blob:
        return "angular"
    return "unknown"
