"""
Token minter — run anti-bot JS token functions WITHOUT a browser.
=================================================================
For anti-bots whose challenge is computable from a *stubbable* environment
(notably Incapsula/Imperva `___utmvc`), you can lift the token-generating JS and
run it in a lightweight JS engine (QuickJS) with a faked `navigator`/`window`/
`document`, minting valid cookies at HTTP speed with zero Chromium.

Honest scope (from the 2026 research): this is viable for LEGACY challenges
(`___utmvc`, simple Akamai). Modern VM-based anti-bots (Akamai v3 sensor_data,
DataDome's 2026 bytecode VM, Kasada, PerimeterX auditor.js) require real canvas/
WebGL/WASM/behavioral signals that a bare engine can't produce — for those,
escalate to Camoufox (installed) or a paid RE-as-a-service API (see arsenal:
hyper_solutions). This module owns the *legacy* path + a general JS-exec host.

Deterministic. No LLM.
"""

from __future__ import annotations

# A realistic browser-environment stub injected before running lifted token JS.
_ENV_STUB = """
var __out = {};
var screen = {width:1920, height:1080, availWidth:1920, availHeight:1055,
              colorDepth:24, pixelDepth:24};
var navigator = {
  userAgent: %(ua)s, platform: %(platform)s, language:'en-US',
  languages:['en-US','en'], hardwareConcurrency:8, deviceMemory:8,
  vendor:'Google Inc.', webdriver:false, plugins:{length:3}, cookieEnabled:true,
  appVersion:'5.0', appName:'Netscape', doNotTrack:null
};
var location = {href:%(href)s, protocol:'https:', host:%(host)s, pathname:'/'};
var documentCookies = %(cookies)s;
var document = {
  cookie: documentCookies,
  createElement:function(){return {getContext:function(){return null;}, style:{}};},
  getElementsByTagName:function(){return [];},
  documentElement:{}, referrer:'', title:''
};
var window = {navigator:navigator, screen:screen, location:location,
              document:document, innerWidth:1920, innerHeight:1055,
              outerWidth:1920, outerHeight:1080, devicePixelRatio:2};
window.window = window; window.top = window; window.self = window;
"""


class JSEngine:
    """A QuickJS execution host with a browser-environment stub."""

    def __init__(self, user_agent: str = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                 "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                 platform: str = "MacIntel", href: str = "https://example.com/",
                 host: str = "example.com", cookies: str = ""):
        try:
            import quickjs
        except Exception as e:
            raise RuntimeError("quickjs not installed (pip install quickjs)") from e
        import json
        self._q = quickjs
        self.ctx = quickjs.Context()
        stub = _ENV_STUB % {
            "ua": json.dumps(user_agent), "platform": json.dumps(platform),
            "href": json.dumps(href), "host": json.dumps(host),
            "cookies": json.dumps(cookies),
        }
        self.ctx.eval(stub)

    def eval(self, js: str):
        """Evaluate JS in the stubbed environment; return the result."""
        return self.ctx.eval(js)

    def run_function(self, script: str, call: str):
        """Load `script` (defines functions), then evaluate `call` (e.g. 'makeToken()')."""
        self.ctx.eval(script)
        return self.ctx.eval(call)


# ---------------------------------------------------------------------------
# Incapsula / Imperva ___utmvc — legacy, engine-solvable
# ---------------------------------------------------------------------------
def solve_incapsula_utmvc(utmvc_script: str, user_agent: str, cookies: str = "",
                          href: str = "https://example.com/") -> dict:
    """
    Run an Incapsula `___utmvc` challenge script in QuickJS and recover the cookie
    value it would set. Follows the documented method (yoghurtbot): the script is
    hex → RC4-decrypt → build a `___utmvc` value from stubbed navigator/document.

    Returns { ok, cookie, note }. `utmvc_script` is the raw challenge JS you
    captured from the 4xx/interstitial response.
    """
    from urllib.parse import urlparse
    host = urlparse(href).netloc
    try:
        eng = JSEngine(user_agent=user_agent, href=href, host=host, cookies=cookies)
    except Exception as e:
        return {"ok": False, "note": str(e)}

    # The real ___utmvc script sets document.cookie internally. We stub a setter
    # that captures the assignment, then run the script.
    capture = """
    var __captured = null;
    Object.defineProperty(document, 'cookie', {
        set: function(v){ __captured = v; },
        get: function(){ return documentCookies; }
    });
    """
    try:
        eng.eval(capture)
        eng.eval(utmvc_script)
        captured = eng.eval("__captured")
        if captured and "___utmvc" in str(captured):
            return {"ok": True, "cookie": captured,
                    "note": "___utmvc minted in QuickJS (no browser)."}
        return {"ok": False, "captured": captured,
                "note": "Script ran but no ___utmvc cookie was set — it may probe an "
                        "unstubbed API (extend the env stub) or be a newer reese84 variant."}
    except Exception as e:
        return {"ok": False, "note": f"execution error: {type(e).__name__}: {str(e)[:150]}. "
                "The script likely touches an unstubbed browser API; add it to the stub."}


def available() -> dict:
    try:
        import quickjs  # noqa: F401
        return {"quickjs": True}
    except Exception:
        return {"quickjs": False}
