"""
Tool arsenal — recommendation KNOWLEDGE, not an engine.
======================================================
A catalog of scraping tools/strategies, each rated (speed, stealth, reliability)
with its capabilities, the anti-bots it defeats, and when to prefer it. The
planner/heal loop query this to pick a stack for a target's protection profile.

This module RUNS NOTHING — it's advisory. The engines it names are actually
implemented in `engines.py` (the fetch ladder) and the browser/solver modules.
Keeping "what we'd recommend" separate from "what we run" is deliberate.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class Tool:
    """A scraping tool available in the arsenal."""
    name: str
    category: str          # browser, http, stealth, ocr, captcha, parser, proxy
    description: str       # For LLM context
    python_import: str     # How to import in generated scraper
    pip_package: str       # pip install requirement
    capabilities: list[str] = field(default_factory=list)
    anti_bot_bypass: list[str] = field(default_factory=list)  # What it can bypass
    speed_rating: int = 5  # 1-10, 10 = fastest
    stealth_rating: int = 5  # 1-10, 10 = most stealthy
    reliability: int = 5   # 1-10, 10 = most reliable
    when_to_use: str = ""  # LLM guidance on when to select this
    code_template: str = ""  # Snippet for generated scrapers
    requires_browser: bool = False
    requires_display: bool = False  # Needs X11 / headful


# ---------------------------------------------------------------------------
# The Arsenal — every tool the LLM can choose from
# ---------------------------------------------------------------------------

ARSENAL: list[Tool] = [
    # === HTTP Clients (no browser needed — fastest) ===
    Tool(
        name="aiohttp",
        category="http",
        description="Async HTTP client. Fastest option for APIs and simple pages.",
        python_import="import aiohttp",
        pip_package="aiohttp",
        capabilities=["http_get", "http_post", "async", "session", "cookies"],
        speed_rating=10,
        stealth_rating=3,
        reliability=8,
        when_to_use="Use when target has a direct API or no anti-bot protection. Fastest.",
        code_template="""async with aiohttp.ClientSession() as session:
    async with session.get(url, headers=HEADERS) as resp:
        data = await resp.json()""",
    ),

    Tool(
        name="httpx",
        category="http",
        description="Modern async HTTP client with HTTP/2 support.",
        python_import="import httpx",
        pip_package="httpx[http2]",
        capabilities=["http_get", "http_post", "async", "http2", "session", "cookies"],
        speed_rating=9,
        stealth_rating=4,
        reliability=9,
        when_to_use="Preferred over aiohttp when HTTP/2 is needed or for cleaner API.",
        code_template="""async with httpx.AsyncClient(http2=True) as client:
    resp = await client.get(url, headers=HEADERS)
    data = resp.json()""",
    ),

    Tool(
        name="curl_cffi",
        category="http",
        description="HTTP client that mimics browser TLS fingerprints (JA3/JA4). Bypasses basic bot detection without a browser. Use the maintained lexiforest fork (live-updatable fingerprint DB — new Chrome versions need only a DB refresh, not a pip upgrade).",
        python_import="from curl_cffi.requests import AsyncSession",
        pip_package="curl_cffi",  # lexiforest/curl_cffi
        capabilities=["http_get", "http_post", "tls_fingerprint", "async", "impersonate"],
        anti_bot_bypass=["basic_tls_check", "ja3_fingerprint", "ja4_fingerprint"],
        speed_rating=9,
        stealth_rating=7,
        reliability=8,
        when_to_use="Default TLS-impersonation client. Use when site checks TLS fingerprints but doesn't need a full browser. Much faster than browser tools.",
        code_template="""async with AsyncSession(impersonate="chrome") as s:
    resp = await s.get(url, headers=HEADERS)
    data = resp.json()""",
    ),

    Tool(
        name="rnet",
        category="http",
        description="Rust-powered (PyO3) async HTTP client with fine-grained JA3/JA4/Akamai + HTTP/2 fingerprint control and 100+ device profiles (up to Chrome 149). Faster than curl_cffi; ships prebuilt wheels (no libcurl build).",
        python_import="import rnet",
        pip_package="rnet",
        capabilities=["http_get", "http_post", "tls_fingerprint", "async", "http2", "impersonate"],
        anti_bot_bypass=["basic_tls_check", "ja3_fingerprint", "ja4_fingerprint", "akamai_fingerprint"],
        speed_rating=10,
        stealth_rating=8,
        reliability=8,
        when_to_use="Modern high-performance alternative to curl_cffi. Prefer when the TLS/HTTP2 impersonation layer is the bottleneck or you need Akamai fingerprints without a browser.",
        code_template="""client = rnet.Client(impersonate=rnet.Impersonate.Chrome131)
resp = await client.get(url, headers=HEADERS)
data = await resp.json()""",
    ),

    Tool(
        name="cloudscraper25",
        category="http",
        description="HTTP client with built-in Cloudflare bypass. Solves JS challenges without a browser.",
        python_import="import cloudscraper25",
        pip_package="cloudscraper25",
        capabilities=["http_get", "http_post", "cloudflare_bypass"],
        anti_bot_bypass=["cloudflare_js_challenge"],
        speed_rating=7,
        stealth_rating=6,
        reliability=6,
        when_to_use="Quick Cloudflare bypass without browser overhead. Try before patchright.",
    ),

    # === Browser Automation (needed for JS-heavy, anti-bot) ===
    Tool(
        name="playwright",
        category="browser",
        description="Industry-standard browser automation. Good JS rendering.",
        python_import="from playwright.async_api import async_playwright",
        pip_package="playwright",
        capabilities=["js_render", "click", "type", "wait", "screenshot", "network_intercept", "pdf"],
        speed_rating=5,
        stealth_rating=4,
        reliability=9,
        requires_browser=True,
        when_to_use="Use for JS-heavy sites without strong anti-bot. Good default browser choice.",
    ),

    Tool(
        name="patchright",
        category="browser",
        description="Playwright fork with built-in stealth patches. Passes most bot detection.",
        python_import="from patchright.async_api import async_playwright",
        pip_package="patchright",
        capabilities=["js_render", "click", "type", "wait", "screenshot", "stealth", "network_intercept"],
        anti_bot_bypass=["cloudflare", "datadome", "basic_detection"],
        speed_rating=5,
        stealth_rating=8,
        reliability=8,
        requires_browser=True,
        when_to_use="Default browser choice when anti-bot exists. Replacement for undetected-chromedriver.",
    ),

    Tool(
        name="scrapling",
        category="browser",
        description="All-in-one stealth fetcher/framework (70k★, very active). Three fetchers: TLS-impersonating HTTP, StealthyFetcher (Camoufox-backed), DynamicFetcher (Playwright). Auto-solves Cloudflare Turnstile; adaptive selectors survive DOM changes. Closest thing to the whole arsenal in one library.",
        python_import="from scrapling.fetchers import StealthyFetcher, Fetcher",
        pip_package="scrapling",
        capabilities=["js_render", "stealth", "tls_fingerprint", "auto_turnstile", "adaptive_selectors", "click", "type"],
        anti_bot_bypass=["cloudflare", "cloudflare_turnstile", "datadome", "akamai", "incapsula"],
        speed_rating=6,
        stealth_rating=9,
        reliability=8,
        requires_browser=True,
        when_to_use="Primary unified fetcher. StealthyFetcher auto-handles Cloudflare Turnstile without extra config. Prefer over raw Camoufox/Playwright for anti-bot sites.",
        code_template="""page = StealthyFetcher.fetch(url, headless=True, solve_cloudflare=True)
rows = page.css('table tr')""",
    ),

    Tool(
        name="zendriver",
        category="browser",
        description="Actively-maintained community fork of nodriver (undetected CDP driver). Adds Docker support, cookie persistence, typed CDP. ~75% out-of-the-box pass on Cloudflare/Akamai/CloudFront in 2026 benchmarks.",
        python_import="import zendriver as zd",
        pip_package="zendriver",
        capabilities=["js_render", "click", "type", "stealth", "cloudflare_bypass", "cookie_persist"],
        anti_bot_bypass=["cloudflare", "cloudflare_turnstile", "datadome", "perimeterx", "akamai"],
        speed_rating=4,
        stealth_rating=9,
        reliability=8,
        requires_browser=True,
        when_to_use="Preferred over nodriver (which has stalled maintenance). Use when Scrapling/patchright fail. Strong on Cloudflare Turnstile and Akamai.",
    ),

    Tool(
        name="nodriver",
        category="browser",
        description="Undetected Chrome driver. Excellent Cloudflare bypass. NOTE: upstream maintenance has stalled — prefer 'zendriver' (a maintained fork) for new work.",
        python_import="import nodriver as uc",
        pip_package="nodriver",
        capabilities=["js_render", "click", "type", "stealth", "cloudflare_bypass"],
        anti_bot_bypass=["cloudflare", "cloudflare_turnstile", "datadome", "perimeterx"],
        speed_rating=4,
        stealth_rating=9,
        reliability=7,
        requires_browser=True,
        when_to_use="Legacy. Use zendriver instead unless you already depend on nodriver.",
    ),

    Tool(
        name="camoufox",
        category="browser",
        description="Firefox with C++-level fingerprint spoofing; the strongest stealth browser tier.",
        python_import="from camoufox.async_api import AsyncCamoufox",
        pip_package="camoufox[geoip]",
        capabilities=["js_render", "click", "type", "fingerprint_spoof", "stealth"],
        anti_bot_bypass=["cloudflare", "datadome", "perimeterx", "akamai", "canvas_fingerprint"],
        speed_rating=3,
        stealth_rating=10,
        reliability=7,
        requires_browser=True,
        requires_display=True,
        when_to_use="Strongest tier — use when other browsers are detected. Spoofs at the C++ level.",
    ),

    Tool(
        name="browserforge",
        category="stealth",
        description="Generates realistic browser fingerprints (headers, navigator, screen).",
        python_import="from browserforge.headers import HeaderGenerator\nfrom browserforge.fingerprints import FingerprintGenerator",
        pip_package="browserforge",
        capabilities=["fingerprint_generation", "header_generation"],
        speed_rating=10,
        stealth_rating=8,
        reliability=9,
        when_to_use="Always pair with browser tools to generate realistic fingerprints.",
    ),

    # === Parsing & Extraction ===
    Tool(
        name="beautifulsoup",
        category="parser",
        description="HTML parser. Reliable, handles malformed HTML.",
        python_import="from bs4 import BeautifulSoup",
        pip_package="beautifulsoup4",
        capabilities=["html_parse", "css_select", "text_extract"],
        speed_rating=6,
        reliability=10,
        when_to_use="Default HTML parser. Use with lxml backend for speed.",
    ),

    Tool(
        name="selectolax",
        category="parser",
        description="Fastest HTML parser. 20x faster than BeautifulSoup.",
        python_import="from selectolax.parser import HTMLParser",
        pip_package="selectolax",
        capabilities=["html_parse", "css_select", "text_extract"],
        speed_rating=10,
        reliability=8,
        when_to_use="Use instead of BS4 when parsing thousands of pages. 20x faster.",
    ),

    Tool(
        name="trafilatura",
        category="parser",
        description="Main content extraction. Strips nav, ads, boilerplate. Gets the meat.",
        python_import="import trafilatura",
        pip_package="trafilatura",
        capabilities=["content_extract", "html_to_text", "metadata_extract"],
        speed_rating=7,
        reliability=8,
        when_to_use="Use when you need article/main content without boilerplate HTML.",
    ),

    # === OCR (for PDFs and images) ===
    Tool(
        name="rapidocr",
        category="ocr",
        description="Fast OCR using ONNX runtime. Good for structured documents.",
        python_import="from rapidocr_onnxruntime import RapidOCR",
        pip_package="rapidocr-onnxruntime",
        capabilities=["ocr", "pdf_text", "image_text"],
        speed_rating=8,
        reliability=7,
        when_to_use="First OCR choice. Fastest, no GPU needed.",
    ),

    Tool(
        name="paddleocr",
        category="ocr",
        description="High accuracy OCR especially for tables and complex layouts.",
        python_import="from paddleocr import PaddleOCR",
        pip_package="paddleocr",
        capabilities=["ocr", "table_ocr", "pdf_text", "layout_analysis"],
        speed_rating=5,
        stealth_rating=5,
        reliability=9,
        when_to_use="Use when RapidOCR misses data. Best for table-heavy PDFs.",
    ),

    Tool(
        name="pymupdf",
        category="ocr",
        description="PDF text extraction (native, not OCR). Fastest for text-based PDFs.",
        python_import="import fitz  # PyMuPDF",
        pip_package="PyMuPDF",
        capabilities=["pdf_text", "pdf_images", "pdf_tables"],
        speed_rating=10,
        reliability=9,
        when_to_use="Always try first for PDFs. If text layer exists, this is instant. Fall back to OCR if empty.",
    ),

    # === CAPTCHA ===
    Tool(
        name="local_solver",
        category="captcha",
        description="FREE, offline CAPTCHA solving. reCAPTCHA v2 via audio-challenge transcription (faster-whisper); hCaptcha via hcaptcha-challenger ONNX models. No API key, no per-solve cost.",
        python_import="from abom81 import solver",
        pip_package="faster-whisper",
        capabilities=["recaptcha_v2", "hcaptcha"],
        speed_rating=5,
        reliability=7,
        when_to_use="Try FIRST when a CAPTCHA blocks scraping — solves reCAPTCHA v2 (audio) and hCaptcha locally for free. Fall back to paid solvers only if this fails.",
        code_template="await solver.auto_solve(page, captcha_type)",
    ),

    Tool(
        name="twocaptcha",
        category="captcha",
        description="CAPTCHA solving API. Solves reCAPTCHA, hCaptcha, Turnstile, image CAPTCHA.",
        python_import="from twocaptcha import TwoCaptcha",
        pip_package="twocaptcha-python",
        capabilities=["recaptcha_v2", "recaptcha_v3", "hcaptcha", "turnstile", "image_captcha"],
        speed_rating=3,
        reliability=8,
        when_to_use="Use when CAPTCHA blocks scraping and it can't be avoided.",
    ),

    Tool(
        name="capsolver",
        category="captcha",
        description="Faster CAPTCHA solver. Better Turnstile support.",
        python_import="import capsolver",
        pip_package="capsolver",
        capabilities=["recaptcha_v2", "recaptcha_v3", "hcaptcha", "turnstile", "funcaptcha"],
        speed_rating=5,
        reliability=8,
        when_to_use="Preferred over 2captcha for Cloudflare Turnstile. Faster solve times.",
    ),

    # === Proxy / Anti-Detection Infrastructure ===
    Tool(
        name="scraperapi",
        category="proxy",
        description="Proxy rotation API with JS rendering option.",
        python_import="# ScraperAPI via URL prefix",
        pip_package="",
        capabilities=["proxy_rotation", "geo_targeting", "js_render"],
        anti_bot_bypass=["ip_ban", "rate_limit", "geo_block"],
        speed_rating=6,
        stealth_rating=8,
        reliability=8,
        when_to_use="Use when site bans IPs or needs geographic diversity.",
    ),

    Tool(
        name="byparr",
        category="proxy",
        description="Self-hosted Cloudflare bypass server, Camoufox-backed. Drop-in replacement for FlareSolverr (same API/port) but far more effective in 2026 — solves CF JS challenge + Turnstile where FlareSolverr scores ~0% on CF Enterprise.",
        python_import="# Byparr via HTTP API (FlareSolverr-compatible)",
        pip_package="",  # run as a service (Docker), not a pip dep
        capabilities=["cloudflare_bypass", "turnstile_solve", "cookie_extraction"],
        anti_bot_bypass=["cloudflare", "cloudflare_turnstile"],
        speed_rating=3,
        stealth_rating=8,
        reliability=8,
        when_to_use="Preferred Cloudflare-bypass proxy service. Use when you need CF cookies via a self-hosted endpoint. Replaces FlareSolverr.",
    ),

    Tool(
        name="flaresolverr",
        category="proxy",
        description="Cloudflare bypass proxy (Selenium+UC). LEGACY — benchmarked ~0% on Cloudflare Enterprise in 2026. Prefer 'byparr'.",
        python_import="# FlareSolverr via HTTP API",
        pip_package="",
        capabilities=["cloudflare_bypass", "cookie_extraction"],
        anti_bot_bypass=["cloudflare"],
        speed_rating=3,
        reliability=5,
        when_to_use="Legacy. Use byparr instead.",
    ),

    Tool(
        name="hyper_solutions",
        category="proxy",
        description="RE-as-a-service API (hypersolutions.co) that returns Akamai/DataDome/Kasada/Incapsula/PerimeterX tokens 'no browser required' — they carry the per-vendor reverse-engineering treadmill server-side. ~€3/1000 solves. The pragmatic answer for modern VM-based anti-bots that can't be lifted-and-run locally.",
        python_import="from hyper_sdk import Session  # hyper-sdk",
        pip_package="hyper-sdk",
        capabilities=[
            "akamai_sensor",
            "datadome_payload",
            "kasada_token",
            "incapsula_reese84",
            "perimeterx",
        ],
        anti_bot_bypass=["akamai", "datadome", "kasada", "incapsula", "perimeterx"],
        speed_rating=7,
        stealth_rating=9,
        reliability=8,
        when_to_use="Last rung for HARD anti-bots (Akamai v3/DataDome-VM/Kasada) where local lift-and-run fails and Camoufox is too slow. Paid; needs an API key.",
    ),

    Tool(
        name="local_token_minter",
        category="proxy",
        description="Run LEGACY anti-bot token JS (Incapsula ___utmvc, simple Akamai) in QuickJS with a stubbed browser env — mint cookies at HTTP speed, no Chromium. See abom81/minter.py.",
        python_import="from abom81 import minter",
        pip_package="quickjs",
        capabilities=["incapsula_utmvc", "js_token_exec"],
        anti_bot_bypass=["incapsula"],
        speed_rating=9,
        stealth_rating=6,
        reliability=6,
        when_to_use="For Incapsula ___utmvc / simple legacy challenges only. Modern VM anti-bots need Camoufox or hyper_solutions instead.",
    ),

    Tool(
        name="residential_proxy",
        category="proxy",
        description="Residential/rotating proxy pool (provider-agnostic: Bright Data, Oxylabs, IPRoyal, etc.). Routes requests through real residential IPs. Mandatory for DataDome/Akamai at scale, which flag datacenter IPs and behavioral patterns.",
        python_import="# proxy via httpx/curl_cffi proxies= param or env ABOM81_PROXY",
        pip_package="",
        capabilities=["proxy_rotation", "residential_ip", "geo_targeting"],
        anti_bot_bypass=["ip_ban", "rate_limit", "geo_block", "datadome_ip", "akamai_ip"],
        speed_rating=5,
        stealth_rating=9,
        reliability=7,
        when_to_use="Add when a site bans datacenter IPs or uses DataDome/Akamai. Default is DIRECT (user IP); flip on via config/env only when needed.",
    ),

    # === Speed / Runtime ===
    Tool(
        name="uvloop",
        category="stealth",  # grouped under runtime helpers
        description="Drop-in libuv-based asyncio event loop. One line (uvloop.install()) for a real scheduling speedup on high-concurrency async scrapers. Not Windows-native.",
        python_import="import uvloop",
        pip_package="uvloop",
        capabilities=["async_speedup"],
        speed_rating=10,
        reliability=9,
        when_to_use="Always add to async scrapers doing many concurrent requests. Free throughput win.",
        code_template="import uvloop; uvloop.install()",
    ),
]


def get_arsenal_for_llm() -> str:
    """
    Format the entire arsenal as a string the LLM can consume.
    This is injected into the LLM's system prompt so it knows
    what tools it can select from.
    """
    lines = ["# Available Scraping Tools\n"]
    categories = {}
    for tool in ARSENAL:
        categories.setdefault(tool.category, []).append(tool)

    for cat, tools in categories.items():
        lines.append(f"\n## {cat.upper()}\n")
        for t in tools:
            lines.append(f"### {t.name}")
            lines.append(f"  Description: {t.description}")
            lines.append(f"  Import: {t.python_import}")
            lines.append(f"  Package: {t.pip_package}")
            lines.append(f"  Speed: {t.speed_rating}/10 | Stealth: {t.stealth_rating}/10 | Reliability: {t.reliability}/10")
            if t.anti_bot_bypass:
                lines.append(f"  Bypasses: {', '.join(t.anti_bot_bypass)}")
            lines.append(f"  When to use: {t.when_to_use}")
            if t.code_template:
                lines.append(f"  Template:\n    {t.code_template}")
            lines.append("")

    return "\n".join(lines)


def get_tools_by_capability(capability: str) -> list[Tool]:
    """Find all tools that have a specific capability."""
    return [t for t in ARSENAL if capability in t.capabilities]


def get_tools_for_antibot(antibot_type: str) -> list[Tool]:
    """Find tools that can bypass a specific anti-bot system."""
    return sorted(
        [t for t in ARSENAL if antibot_type in t.anti_bot_bypass],
        key=lambda t: t.stealth_rating,
        reverse=True,
    )


def get_fastest_tools(category: str = None) -> list[Tool]:
    """Get tools sorted by speed, optionally filtered by category."""
    tools = ARSENAL if not category else [t for t in ARSENAL if t.category == category]
    return sorted(tools, key=lambda t: t.speed_rating, reverse=True)


# ---------------------------------------------------------------------------
# MCP-facing helpers — return plain dicts/JSON for the driving AI
# ---------------------------------------------------------------------------

def tool_to_dict(t: Tool) -> dict:
    """Serialize a Tool to a plain dict (for MCP tool responses)."""
    from dataclasses import asdict
    return asdict(t)


def get_tool(name: str) -> Optional[Tool]:
    """Look up a single tool by name."""
    for t in ARSENAL:
        if t.name == name:
            return t
    return None


def query_arsenal(
    category: Optional[str] = None,
    bypasses: Optional[str] = None,
    capability: Optional[str] = None,
    min_speed: int = 0,
    min_stealth: int = 0,
    sort_by: str = "reliability",
) -> list[dict]:
    """
    Flexible query over the arsenal for the driving AI.

    Args:
        category:   http | browser | stealth | parser | ocr | captcha | proxy
        bypasses:   anti-bot system the tool must defeat (e.g. "cloudflare")
        capability: required capability (e.g. "js_render", "pdf_text")
        min_speed / min_stealth: rating floors (1-10)
        sort_by:    speed_rating | stealth_rating | reliability

    Returns a list of tool dicts, best-first.
    """
    results = list(ARSENAL)
    if category:
        results = [t for t in results if t.category == category]
    if bypasses:
        results = [t for t in results if bypasses.lower() in
                   [b.lower() for b in t.anti_bot_bypass]]
    if capability:
        results = [t for t in results if capability in t.capabilities]
    results = [t for t in results
               if t.speed_rating >= min_speed and t.stealth_rating >= min_stealth]
    key = sort_by if sort_by in ("speed_rating", "stealth_rating", "reliability") else "reliability"
    results.sort(key=lambda t: getattr(t, key), reverse=True)
    return [tool_to_dict(t) for t in results]


def recommend_stack(
    has_api: bool = False,
    anti_bot: str = "none",
    captcha: str = "none",
    needs_js: bool = False,
    has_pdfs: bool = False,
) -> dict:
    """
    Deterministically recommend an ordered tool stack for a protection profile.
    Pure heuristics — the driving AI can accept, reorder, or override.
    """
    stack: list[str] = []
    reasoning: list[str] = []

    # 1. Fetch layer — an ESCALATION LADDER, fastest-viable first. The self-heal
    #    loop walks this order until one engine succeeds.
    if anti_bot in ("cloudflare", "cloudflare_turnstile") or captcha == "turnstile":
        if captcha == "turnstile" or anti_bot == "cloudflare_turnstile":
            stack += ["scrapling", "zendriver", "camoufox", "byparr"]
            reasoning.append("Cloudflare Turnstile → Scrapling StealthyFetcher (auto-solves), "
                             "escalate to zendriver/camoufox, then the byparr service")
        else:
            stack += ["cloudscraper25", "curl_cffi", "rnet", "scrapling", "byparr"]
            reasoning.append("Cloudflare JS → headless bypass (cloudscraper25/curl_cffi/rnet) "
                             "first, escalate to Scrapling then the byparr service")
    elif anti_bot in ("datadome", "perimeterx", "akamai"):
        stack += ["scrapling", "camoufox", "zendriver"]
        reasoning.append(f"{anti_bot} → heavy fingerprint spoofing (Scrapling/Camoufox/zendriver) "
                         "+ residential proxy strongly recommended")
    elif needs_js or anti_bot != "none":
        stack += ["patchright", "scrapling", "playwright"]
        reasoning.append("JS render / mild anti-bot → stealth browser")
    elif has_api:
        stack += ["rnet", "httpx", "curl_cffi"]
        reasoning.append("Clean API → fastest client (rnet), httpx, TLS-impersonation fallback")
    else:
        stack += ["curl_cffi", "rnet", "httpx"]
        reasoning.append("Static HTML → HTTP client with browser TLS fingerprint")

    # 2. CAPTCHA solver — local (free) first, paid as fallback
    if captcha and captcha not in ("none", ""):
        if not (captcha == "turnstile" and "scrapling" in stack):
            if captcha in ("recaptcha_v2", "recaptcha_v3", "hcaptcha"):
                stack.append("local_solver")
                reasoning.append(f"CAPTCHA {captcha} → try FREE local_solver first "
                                 "(whisper audio / ONNX), paid solver as fallback")
            stack.append("capsolver" if captcha == "turnstile" else "twocaptcha")
            reasoning.append(f"CAPTCHA {captcha} → paid solver fallback")

    # 3. Proxy layer — DEFAULT DIRECT (user IP). Only recommend residential when
    #    the protection profile actually demands it.
    if anti_bot in ("datadome", "perimeterx", "akamai"):
        stack.append("residential_proxy")
        reasoning.append("Datacenter-IP-sensitive protection → residential_proxy "
                         "(off by default; enable via config when direct IP gets blocked)")

    # 3. Parser
    stack.append("selectolax" if not has_api else "beautifulsoup")
    reasoning.append("Parser: selectolax for volume, beautifulsoup for robustness")

    # 4. Document handling
    if has_pdfs:
        stack += ["pymupdf", "rapidocr"]
        reasoning.append("PDFs → native text extraction first, OCR fallback")

    # 5. Always pair browsers with fingerprint generation
    if any(get_tool(s) and get_tool(s).requires_browser for s in stack):
        stack.append("browserforge")
        reasoning.append("Browser in stack → generate realistic fingerprints")

    # dedupe, preserve order
    seen, ordered = set(), []
    for s in stack:
        if s not in seen and get_tool(s):
            seen.add(s)
            ordered.append(s)

    # Be explicit about what the runtime actually executes vs. what is advisory.
    # Only these are wired into fetch/engines/solver; the rest are recommendations
    # the caller would have to install and drive themselves.
    runtime_backed = {"httpx", "curl_cffi", "scrapling", "camoufox", "selectolax",
                      "beautifulsoup", "browserforge", "local_solver", "pymupdf", "rapidocr",
                      "residential_proxy", "capsolver", "twocaptcha"}
    return {
        "recommended_stack": ordered,
        "runtime_backed": [s for s in ordered if s in runtime_backed],
        "advisory_only": [s for s in ordered if s not in runtime_backed],
        "note": "runtime_backed entries run in this toolkit; advisory_only are "
                "catalog suggestions you'd install and drive yourself.",
        "reasoning": reasoning,
        "tools": [tool_to_dict(get_tool(s)) for s in ordered if get_tool(s)],
    }
