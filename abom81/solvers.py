"""
Paid anti-bot token solvers — the last mile you can't compute.
=============================================================
For challenges no OSS bypass reliably beats (DataDome, Kasada `ips`, Akamai
sensor, Cloudflare Turnstile at scale), the pragmatic move is a solver API that
returns a valid token. This wraps CapSolver and 2Captcha behind one interface.

The v3 pipeline (`magic_scraper/captcha.py`) calls `solve_twocaptcha` first and falls
back to a person in a visible browser. These providers are config-keyed and OFF by default — with no
key set every call returns a structured `dependency`/`config` error, so nothing
silently spends money or claims a solve it didn't make.

Configure in `config.toml [solvers]` or via env:

    [solvers]
    capsolver_api_key  = "..."   # or ABOM81_CAPSOLVER_KEY   (DataDome/Kasada/Akamai/Turnstile/reCAPTCHA)
    twocaptcha_api_key = "..."   # or ABOM81_2CAPTCHA_KEY    (Turnstile/reCAPTCHA)

Every method returns {ok:true, token, provider, cost?} or a structured error.
Deterministic control flow. No LLM.
"""

from __future__ import annotations

import os
import time

import httpx

from abom81.config import settings
from abom81 import errors

_CAPSOLVER = "https://api.capsolver.com"
_2CAPTCHA = "https://api.2captcha.com"


def _key(name: str, env: str) -> str:
    return os.getenv(env) or str(settings.solvers.get(name, "") or "")


def twocaptcha_key() -> str:
    """Environment, then config.toml, then the Keychain item SecretBridge saved.

    config.toml holds only the SecretBridge id ([solvers].twocaptcha_secret_id), never the key.
    """
    key = _key("twocaptcha_api_key", "ABOM81_2CAPTCHA_KEY")
    secret_id = settings.solvers.get("twocaptcha_secret_id", "")
    if key or not secret_id:
        return key
    from abom81.openai_provider import _keychain_secret

    return _keychain_secret(str(secret_id)) or ""


def available() -> dict:
    """Which paid solver providers are configured (keys present)."""
    return {
        "capsolver": bool(_key("capsolver_api_key", "ABOM81_CAPSOLVER_KEY")),
        "twocaptcha": bool(twocaptcha_key()),
    }


# ---------------------------------------------------------------------------
# CapSolver — broadest coverage (DataDome / Kasada / Akamai / Turnstile / reCAPTCHA)
# ---------------------------------------------------------------------------
def _capsolver_task(task: dict, timeout: int = 120) -> dict:
    key = _key("capsolver_api_key", "ABOM81_CAPSOLVER_KEY")
    if not key:
        return errors.error("config", "CapSolver key not set (config [solvers].capsolver_api_key "
                            "or ABOM81_CAPSOLVER_KEY)")
    try:
        with httpx.Client(timeout=30) as c:
            created = c.post(f"{_CAPSOLVER}/createTask",
                             json={"clientKey": key, "task": task}).json()
            if created.get("errorId"):
                return errors.error("blocked", f"CapSolver: {created.get('errorDescription')}",
                                    provider="capsolver")
            tid = created.get("taskId")
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                time.sleep(3)
                r = c.post(f"{_CAPSOLVER}/getTaskResult",
                           json={"clientKey": key, "taskId": tid}).json()
                if r.get("status") == "ready":
                    sol = r.get("solution", {})
                    token = (sol.get("token") or sol.get("gRecaptchaResponse")
                             or sol.get("cookie") or sol.get("userAgent"))
                    from abom81 import cost as _cost
                    try:                                    # record spend if reported
                        _cost.current().add_solver(usd=float(r.get("cost") or 0.0), n=1)
                    except Exception:
                        _cost.current().add_solver(n=1)
                    return {"ok": True, "provider": "capsolver", "token": token, "solution": sol}
                if r.get("errorId"):
                    return errors.error("blocked", f"CapSolver: {r.get('errorDescription')}",
                                        provider="capsolver")
            return errors.error("timeout", "CapSolver task did not finish in time",
                                provider="capsolver")
    except Exception as e:
        return errors.from_exception(e, provider="capsolver")


def solve_turnstile(url: str, sitekey: str, action: str = "") -> dict:
    """Cloudflare Turnstile → token. CapSolver first, else 2Captcha."""
    if available()["capsolver"]:
        task = {"type": "AntiTurnstileTaskProxyLess", "websiteURL": url, "websiteKey": sitekey}
        if action:
            task["metadata"] = {"action": action}
        return _capsolver_task(task)
    return solve_twocaptcha("turnstile", url, sitekey, **({"action": action} if action else {}))


def solve_recaptcha_v2(url: str, sitekey: str) -> dict:
    """reCAPTCHA v2 → token (CapSolver when configured, else 2Captcha)."""
    if available()["capsolver"]:
        return _capsolver_task({"type": "ReCaptchaV2TaskProxyLess",
                                "websiteURL": url, "websiteKey": sitekey})
    return solve_twocaptcha("recaptcha", url, sitekey)


def solve_datadome(url: str, captcha_url: str = "", proxy: str = "",
                   user_agent: str = "") -> dict:
    """DataDome slider/interstitial → cookie. Requires CapSolver."""
    task = {"type": "DataDomeSliderTask", "websiteURL": url,
            "captchaUrl": captcha_url or url, "userAgent": user_agent}
    if proxy:
        task["type"] = "DataDomeSliderTask"
        task["proxy"] = proxy
    return _capsolver_task(task)


def solve_akamai_sensor(url: str, user_agent: str = "") -> dict:
    """Akamai Bot Manager sensor data → token. Requires CapSolver."""
    return _capsolver_task({"type": "AntiAkamaiBMPTask", "packageName": url,
                            "userAgent": user_agent})


def solve_kasada(url: str, user_agent: str = "") -> dict:
    """Kasada ips/ct payload → token. Requires CapSolver."""
    return _capsolver_task({"type": "AntiKasadaTask", "pjsUrl": url, "userAgent": user_agent})


# ---------------------------------------------------------------------------
# 2Captcha — default solver for the v3 pipeline (magic_scraper.captcha)
# ---------------------------------------------------------------------------
_2CAPTCHA_TASKS = {
    "recaptcha": "RecaptchaV2TaskProxyless",
    "recaptcha_enterprise": "RecaptchaV2EnterpriseTaskProxyless",
    "turnstile": "TurnstileTaskProxyless",
}


def solve_twocaptcha(kind: str, url: str, sitekey: str, timeout: int = 120, **extra) -> dict:
    """Solve with 2Captcha's human workers (API v2). `extra` holds optional task fields.

    The key travels only in the POST body, so it cannot appear in logged URLs.
    """
    key = twocaptcha_key()
    if not key:
        return errors.error("config", "2Captcha key not set (ABOM81_2CAPTCHA_KEY)")
    if kind not in _2CAPTCHA_TASKS:
        return errors.error("unsupported", f"2Captcha has no documented task for {kind}",
                            provider="twocaptcha")

    def failed(reply: dict) -> dict:
        code = reply.get("errorCode")
        return errors.error("blocked", f"2Captcha: {code or reply.get('errorDescription')}",
                            provider="twocaptcha", error_code=code)

    try:
        with httpx.Client(timeout=30) as c:
            task = {"type": _2CAPTCHA_TASKS[kind], "websiteURL": url, "websiteKey": sitekey, **extra}
            created = c.post(f"{_2CAPTCHA}/createTask", json={"clientKey": key, "task": task}).json()
            if created.get("errorId") or not created.get("taskId"):
                return failed(created)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                time.sleep(5)
                res = c.post(f"{_2CAPTCHA}/getTaskResult",
                             json={"clientKey": key, "taskId": created["taskId"]}).json()
                if res.get("errorId"):
                    return failed(res)
                if res.get("status") == "ready":
                    from abom81 import cost as _cost
                    _cost.current().add_solver(usd=float(res.get("cost") or 0), n=1)
                    solution = res.get("solution") or {}
                    token = solution.get("token") or solution.get("gRecaptchaResponse")
                    if not token:
                        return errors.error("parse", "2Captcha returned no token", provider="twocaptcha")
                    return {"ok": True, "provider": "twocaptcha", "token": token}
            return errors.error("timeout", "2Captcha did not finish in time", provider="twocaptcha")
    except Exception as e:
        return errors.from_exception(e, provider="twocaptcha")


# Challenge type → solver function, for the fetch ladder's fallback.
SOLVERS = {
    "turnstile": solve_turnstile,
    "recaptcha_v2": solve_recaptcha_v2,
    "datadome": solve_datadome,
    "akamai": solve_akamai_sensor,
    "kasada": solve_kasada,
}
