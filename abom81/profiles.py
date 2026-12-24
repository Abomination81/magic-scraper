"""
Browser profiles — one coherent identity across every fingerprint surface.
==========================================================================
A common tell: an HTTP client sends a Chrome User-Agent but a Firefox JA4, or a
Chrome UA with no `sec-ch-ua` client hints, or headers in the wrong order. Each
mismatch is a cheap signal for anti-bot. This module pins ONE real browser
profile per request and derives every surface from it so they agree:

  • the curl_cffi impersonate target and the rnet impersonate enum (→ TLS/JA4,
    HTTP/2 SETTINGS + Akamai order),
  • the User-Agent,
  • the sec-ch-ua / sec-ch-ua-platform / sec-ch-ua-mobile Client Hints,
  • Accept / Accept-Language / Accept-Encoding,
  • the header ORDER a real browser uses.

Rotate profiles coherently instead of randomising individual fields. Zero deps.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field


@dataclass
class Profile:
    name: str
    user_agent: str
    curl_impersonate: str      # curl_cffi impersonate= target
    rnet_impersonate: str      # rnet.Impersonate.<name>
    platform: str              # navigator.platform-ish, for coherence checks
    sec_ch_ua: str = ""        # "" for Firefox/Safari (they don't send UA-CH)
    sec_ch_ua_platform: str = ""
    is_mobile: bool = False
    sends_sec_fetch: bool = True     # Chromium + Firefox send Sec-Fetch-*; Safari does not
    accept: str = ("text/html,application/xhtml+xml,application/xml;q=0.9,"
                   "image/avif,image/webp,image/apng,*/*;q=0.8")
    accept_language: str = "en-US,en;q=0.9"
    accept_encoding: str = "gzip, deflate, br, zstd"
    # header names in the order this browser emits them
    header_order: list = field(default_factory=list)

    def headers(self, accept: str = "", extra: dict = None,
                navigation: bool = True, referer: str = "") -> dict:
        """Build an ordered header dict coherent with this profile. `navigation`
        adds the Sec-Fetch-* set a real top-level document request carries — a
        common bot tell when missing."""
        h = {"User-Agent": self.user_agent}
        if self.sec_ch_ua:
            h["sec-ch-ua"] = self.sec_ch_ua
            h["sec-ch-ua-mobile"] = "?1" if self.is_mobile else "?0"
            h["sec-ch-ua-platform"] = self.sec_ch_ua_platform
        h["Accept"] = accept or self.accept
        if navigation:
            h["Upgrade-Insecure-Requests"] = "1"
        h["Accept-Language"] = self.accept_language
        h["Accept-Encoding"] = self.accept_encoding
        if navigation and self.sends_sec_fetch:
            # a top-level navigation: cross-site if we arrived via a referer, else none
            h["Sec-Fetch-Site"] = "cross-site" if referer else "none"
            h["Sec-Fetch-Mode"] = "navigate"
            h["Sec-Fetch-User"] = "?1"
            h["Sec-Fetch-Dest"] = "document"
        if referer:
            h["Referer"] = referer
        if extra:
            h.update(extra)
        # reorder to the browser's emission order where we have it
        if self.header_order:
            ordered = {k: h[k] for k in self.header_order if k in h}
            for k, v in h.items():
                ordered.setdefault(k, v)
            return ordered
        return h


# A small set of current, real desktop profiles. Keep coherent: UA version ↔
# sec-ch-ua version ↔ impersonate target.
PROFILES: list[Profile] = [
    Profile(
        name="chrome131_win",
        user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
        curl_impersonate="chrome131", rnet_impersonate="Chrome131", platform="Win32",
        sec_ch_ua='"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
        sec_ch_ua_platform='"Windows"',
        header_order=["Host", "Connection", "sec-ch-ua", "sec-ch-ua-mobile",
                      "sec-ch-ua-platform", "User-Agent", "Accept", "Accept-Encoding",
                      "Accept-Language"],
    ),
    Profile(
        name="chrome131_mac",
        user_agent=("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
        curl_impersonate="chrome131", rnet_impersonate="Chrome131", platform="MacIntel",
        sec_ch_ua='"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
        sec_ch_ua_platform='"macOS"',
        header_order=["Host", "Connection", "sec-ch-ua", "sec-ch-ua-mobile",
                      "sec-ch-ua-platform", "User-Agent", "Accept", "Accept-Encoding",
                      "Accept-Language"],
    ),
    Profile(
        name="firefox133_win",
        user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) "
                    "Gecko/20100101 Firefox/133.0"),
        curl_impersonate="firefox133", rnet_impersonate="Firefox133", platform="Win32",
        accept=("text/html,application/xhtml+xml,application/xml;q=0.9,"
                "image/avif,image/webp,image/png,image/svg+xml,*/*;q=0.8"),
        accept_encoding="gzip, deflate, br, zstd",
        header_order=["Host", "User-Agent", "Accept", "Accept-Language",
                      "Accept-Encoding", "Connection"],
    ),
    Profile(
        name="safari17_mac",
        user_agent=("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
                    "(KHTML, like Gecko) Version/17.4 Safari/605.1.15"),
        curl_impersonate="safari17_0", rnet_impersonate="Safari17", platform="MacIntel",
        sends_sec_fetch=False, accept_encoding="gzip, deflate, br",
        header_order=["Host", "Accept", "Accept-Encoding", "Connection",
                      "Accept-Language", "User-Agent"],
    ),
    Profile(
        name="chrome136_win",
        user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"),
        curl_impersonate="chrome136", rnet_impersonate="Chrome136", platform="Win32",
        sec_ch_ua='"Google Chrome";v="136", "Chromium";v="136", "Not.A/Brand";v="99"',
        sec_ch_ua_platform='"Windows"',
        header_order=["Host", "Connection", "sec-ch-ua", "sec-ch-ua-mobile",
                      "sec-ch-ua-platform", "User-Agent", "Accept", "Accept-Encoding",
                      "Accept-Language"],
    ),
    Profile(
        name="firefox_esr_linux",
        user_agent=("Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"),
        curl_impersonate="firefox133", rnet_impersonate="Firefox128", platform="Linux x86_64",
        accept_encoding="gzip, deflate, br, zstd",
        header_order=["Host", "User-Agent", "Accept", "Accept-Language",
                      "Accept-Encoding", "Connection"],
    ),
    Profile(
        name="edge131_win",
        user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"),
        curl_impersonate="edge131", rnet_impersonate="Edge131", platform="Win32",
        sec_ch_ua='"Microsoft Edge";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
        sec_ch_ua_platform='"Windows"',
        header_order=["Host", "Connection", "sec-ch-ua", "sec-ch-ua-mobile",
                      "sec-ch-ua-platform", "User-Agent", "Accept", "Accept-Encoding",
                      "Accept-Language"],
    ),
    Profile(
        name="chrome_android",
        user_agent=("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"),
        curl_impersonate="chrome131_android", rnet_impersonate="Chrome131", platform="Linux armv8l",
        sec_ch_ua='"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
        sec_ch_ua_platform='"Android"', is_mobile=True,
        header_order=["Host", "Connection", "sec-ch-ua", "sec-ch-ua-mobile",
                      "sec-ch-ua-platform", "User-Agent", "Accept", "Accept-Encoding",
                      "Accept-Language"],
    ),
]

_BY_NAME = {p.name: p for p in PROFILES}


def pick(seed=None, name: str = "") -> Profile:
    """A coherent profile — a named one, or a rotated pick (deterministic if seeded)."""
    if name and name in _BY_NAME:
        return _BY_NAME[name]
    rng = random.Random(seed) if seed is not None else random
    return rng.choice(PROFILES)


def get(name: str) -> Profile | None:
    return _BY_NAME.get(name)


def match_ua(user_agent: str) -> Profile:
    """Pick the profile whose browser family matches a given UA — so a cookie
    obtained by (say) Camoufox/Firefox is replayed with a Firefox impersonation."""
    ua = (user_agent or "").lower()
    if "firefox" in ua:
        return _BY_NAME["firefox133_win"]
    if "safari" in ua and "chrome" not in ua:
        return _BY_NAME["safari17_mac"]
    if "mac os x" in ua or "macintosh" in ua:
        return _BY_NAME["chrome131_mac"]
    return _BY_NAME["chrome131_win"]
