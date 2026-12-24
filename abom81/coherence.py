"""
Fingerprint-coherence linter — catch the inconsistencies detectors catch.
========================================================================
Modern bot detection (DataDome, FP-Scanner, FP-Inconsistent — arXiv 2406.07647,
which cut DataDome evasion 48% this way) doesn't need to catch a *missing* signal;
it catches CONTRADICTIONS: a spoofed canvas that doesn't match the claimed GPU, a
UA that disagrees with navigator.platform or the UA-Client-Hints, a timezone that
doesn't match the language, an immutable attribute that changed mid-session.

This lints a browser fingerprint for those cross-signal contradictions BEFORE the
target does — so you fix them instead of getting silently scored as a bot.

Deterministic. No LLM. Feed it the fingerprint your stealth browser presents
(gathered via CDP / a page probe), get back a ranked list of tells.
"""

from __future__ import annotations


# OS tokens as they appear in a real UA vs navigator.platform
_UA_OS = {
    "windows": ["Windows NT"],
    "macos": ["Macintosh", "Mac OS X"],
    "linux": ["Linux", "X11"],
    "android": ["Android"],
    "ios": ["iPhone", "iPad", "CPU OS"],
}
_PLATFORM_OS = {
    "windows": ["Win32", "Win64", "Windows"],
    "macos": ["MacIntel", "Mac"],
    "linux": ["Linux x86_64", "Linux"],
    "android": ["Linux armv", "Linux aarch64", "Android"],
    "ios": ["iPhone", "iPad"],
}


def _os_from(text, table):
    t = (text or "")
    for os_name, toks in table.items():
        if any(tok.lower() in t.lower() for tok in toks):
            return os_name
    return None


def lint(fp: dict) -> dict:
    """
    Lint a fingerprint for cross-signal inconsistencies.

    Expected (all optional) keys:
        user_agent, ua_ch_platform (Sec-CH-UA-Platform / navigator.userAgentData.platform),
        navigator_platform, webgl_vendor, webgl_renderer, canvas_os_hint,
        timezone, languages (list), tls_ja4 / ja4h, http2_akamai, webdriver,
        headless (bool), plugins_count, fonts (list), hardware_concurrency,
        device_memory, screen (w,h), and `immutable_prev` (a prior snapshot dict
        of attributes that must not change within a session).

    Returns { coherent: bool, score: 0-100, issues: [{signal, severity, detail}] }.
    """
    issues = []

    ua = fp.get("user_agent", "")
    ua_os = _os_from(ua, _UA_OS)
    plat_os = _os_from(fp.get("navigator_platform", ""), _PLATFORM_OS)
    chp = (fp.get("ua_ch_platform", "") or "").strip('"').lower()

    # 1. UA ↔ navigator.platform ↔ UA-CH platform
    if ua_os and plat_os and ua_os != plat_os:
        issues.append({"signal": "ua_vs_platform", "severity": "high",
                       "detail": f"UA says {ua_os} but navigator.platform says {plat_os}"})
    if ua_os and chp and chp not in ("", "unknown"):
        chp_norm = {"macos": "macos", "mac os x": "macos", "windows": "windows",
                    "linux": "linux", "android": "android"}.get(chp, chp)
        if chp_norm != ua_os and chp_norm in ("windows", "macos", "linux", "android"):
            issues.append({"signal": "ua_vs_uach", "severity": "high",
                           "detail": f"UA says {ua_os} but Sec-CH-UA-Platform says {chp}"})

    # 2. WebGL/canvas GPU ↔ claimed OS
    renderer = (fp.get("webgl_renderer", "") or "").lower()
    if renderer and ua_os:
        if "apple" in renderer and ua_os != "macos" and ua_os != "ios":
            issues.append({"signal": "gpu_vs_os", "severity": "high",
                           "detail": f"WebGL renderer '{renderer[:40]}' is Apple GPU but OS is {ua_os}"})
        if ("nvidia" in renderer or "amd" in renderer or "intel" in renderer) and ua_os in ("ios",):
            issues.append({"signal": "gpu_vs_os", "severity": "high",
                           "detail": f"Desktop GPU '{renderer[:40]}' on claimed {ua_os}"})
        if "swiftshader" in renderer or "llvmpipe" in renderer or "mesa" in renderer:
            issues.append({"signal": "software_gpu", "severity": "high",
                           "detail": f"Software renderer '{renderer[:30]}' — classic headless tell"})

    # 3. Automation tells
    if fp.get("webdriver") is True:
        issues.append({"signal": "webdriver", "severity": "high",
                       "detail": "navigator.webdriver === true"})
    if "headlesschrome" in ua.lower():
        issues.append({"signal": "headless_ua", "severity": "high",
                       "detail": "UA contains 'HeadlessChrome'"})
    if fp.get("cdp_stack_leak") is True:
        issues.append({"signal": "cdp_error_stack", "severity": "high",
                       "detail": "Error.stack getter fires under CDP — reveals DevTools control (Castle 2024 tell)"})
    for g in ("__playwright__binding__", "__pwInitScripts", "_phantom", "callPhantom",
              "__nightmare", "__selenium_unwrapped"):
        if g in (fp.get("window_globals") or []):
            issues.append({"signal": "automation_global", "severity": "high",
                           "detail": f"automation global present: {g}"})

    # 4. Timezone ↔ language plausibility (soft)
    tz = (fp.get("timezone", "") or "")
    langs = fp.get("languages") or []
    lang0 = (langs[0] if langs else "").lower()
    if tz and lang0:
        if tz.startswith("America/") and lang0.startswith(("ja", "zh", "ko", "ru", "de")):
            issues.append({"signal": "tz_vs_lang", "severity": "low",
                           "detail": f"timezone {tz} with primary language {lang0} is unusual"})

    # 5. Network-layer ↔ claimed browser
    if fp.get("http2_akamai") and ua and "chrome" in ua.lower():
        # a real signal only if you have a reference; flag missing verification
        pass
    if fp.get("tls_ja4") in (None, "", "unknown"):
        issues.append({"signal": "ja4_unverified", "severity": "medium",
                       "detail": "No JA4/TLS fingerprint provided — verify it matches real Chrome at tls.peet.ws"})

    # 6. Hardware plausibility
    hc = fp.get("hardware_concurrency")
    if hc is not None and (hc <= 0 or hc > 128):
        issues.append({"signal": "hardware_concurrency", "severity": "medium",
                       "detail": f"implausible hardwareConcurrency={hc}"})
    if ua_os == "macos" and fp.get("device_memory") not in (None, 8, 16, 32, 64):
        # macOS never reports odd deviceMemory values
        issues.append({"signal": "device_memory", "severity": "low",
                       "detail": f"unusual deviceMemory={fp.get('device_memory')} for macOS"})

    # 7. Immutable-attribute drift within a session
    prev = fp.get("immutable_prev") or {}
    for k in ("user_agent", "navigator_platform", "timezone", "webgl_renderer",
              "hardware_concurrency", "device_memory"):
        if k in prev and k in fp and prev[k] not in (None, "") and prev[k] != fp[k]:
            issues.append({"signal": f"drift_{k}", "severity": "high",
                           "detail": f"{k} changed mid-session: {prev[k]!r} → {fp[k]!r}"})

    high = sum(1 for i in issues if i["severity"] == "high")
    med = sum(1 for i in issues if i["severity"] == "medium")
    score = max(0, 100 - high * 25 - med * 10 - (len(issues) - high - med) * 3)
    issues.sort(key=lambda i: {"high": 0, "medium": 1, "low": 2}[i["severity"]])
    return {
        "coherent": high == 0,
        "score": score,
        "issues": issues,
        "summary": (f"{high} high, {med} medium, {len(issues)-high-med} low severity issue(s)"
                    if issues else "No coherence issues detected."),
    }


# Small helper snippet the extension / a page-probe can run to gather a fingerprint
PROBE_JS = r"""
(() => {
  const gl = document.createElement('canvas').getContext('webgl');
  const dbg = gl && gl.getExtension('WEBGL_debug_renderer_info');
  let cdpLeak = false;
  try { const e = new Error(); Object.defineProperty(e, 'stack', { get(){ cdpLeak = true; return ''; } }); console.debug(e); } catch(_){}
  return {
    user_agent: navigator.userAgent,
    navigator_platform: navigator.platform,
    ua_ch_platform: (navigator.userAgentData && navigator.userAgentData.platform) || '',
    webgl_vendor: dbg ? gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL) : '',
    webgl_renderer: dbg ? gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) : '',
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    languages: navigator.languages,
    webdriver: navigator.webdriver,
    hardware_concurrency: navigator.hardwareConcurrency,
    device_memory: navigator.deviceMemory,
    cdp_stack_leak: cdpLeak,
    window_globals: Object.keys(window).filter(k => /playwright|phantom|selenium|nightmare|__pw/i.test(k)),
  };
})()
"""
