"""Private, leased browser profiles. Public results contain metadata only."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import stat
import time
from http.cookiejar import Cookie
from pathlib import Path
from uuid import uuid4
from typing import Literal
from urllib.parse import urlsplit

from filelock import FileLock, Timeout as LockTimeout
from pydantic import Field

from .artifacts import atomic_write
from .models import DiscoveryRequest
from .urls import SECRET, normalize_url, origin
from .credentials import (
    binding_key,
    material_fingerprint,
    observe,
    request_context,
    selected_headers,
    validate,
)
from .session_probe import SessionProbe
from .state_paths import data_dir

PROFILE_NAME = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"
MAX_PROFILE_BYTES = 8_000_000

DEFAULT_PROFILES = data_dir() / "profiles"


def domain_matches(host, domain):
    return host == domain.lstrip(".") or (domain.startswith(".") and host.endswith(domain))


def profile_path(name, directory=None):
    if not re.fullmatch(PROFILE_NAME, name):
        raise ValueError("Invalid access profile name")
    root = Path(directory or DEFAULT_PROFILES).expanduser().absolute()
    if root.is_symlink() or any(p.is_symlink() for p in root.parents):
        raise ValueError("Profile directory cannot traverse symbolic links")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt" and stat.S_IMODE(root.stat().st_mode) & 0o077:
        raise ValueError("Profile directory must have private permissions (0700)")
    return root / (name + ".json")


class ProfileLease:
    def __init__(self, name, directory=None, *, create=False, allow_expired=False):
        self.name = name
        self.path = profile_path(name, directory)
        self.lock = FileLock(str(self.path.with_suffix(".lock")), timeout=0)
        self.closed = False
        self.dirty = False
        self.data = None
        if self.path.is_symlink() or self.path.with_suffix(".lock").is_symlink():
            raise ValueError("Profile artifacts cannot be symbolic links")
        try:
            self.lock.acquire()
        except LockTimeout:
            raise ValueError("Access profile is busy in another run") from None
        try:
            if self.path.exists():
                if self.path.stat().st_size > MAX_PROFILE_BYTES:
                    raise ValueError("Access profile exceeds size limit")
                if os.name != "nt" and stat.S_IMODE(self.path.stat().st_mode) & 0o077:
                    raise ValueError("Access profile must have private permissions (0600)")
                try:
                    self.data = json.loads(self.path.read_text())
                    if (
                        self.data["schema_version"] != 1
                        or not self.data["id"]
                        or not self.data["origins"]
                        or not isinstance(self.data["storage"], dict)
                    ):
                        raise ValueError()
                    for value in self.data["origins"]:
                        if origin(normalize_url(value)) != value:
                            raise ValueError()
                    if self.data.get("credential_policy", "legacy_origin") not in {"scoped", "legacy_origin"}:
                        raise ValueError("Invalid credential policy")
                    bindings = self.data.get("access_bindings", {})
                    if not isinstance(bindings, dict) or len(bindings) > 2000:
                        raise ValueError("Invalid credential binding registry")
                    for key, entry in bindings.items():
                        validate(self, key, entry)
                    if not allow_expired and self.data["expires_at"] <= time.time():
                        raise ValueError("Access profile expired; prepare it again")
                except (KeyError, TypeError, json.JSONDecodeError):
                    raise ValueError("Invalid access profile format") from None
            elif not create:
                raise ValueError("Access profile does not exist; prepare it first")
        except BaseException:
            self.lock.release()
            raise

    def permits(self, url):
        try:
            return bool(self.data and origin(normalize_url(url)) in self.data["origins"])
        except ValueError:
            return False

    def metadata(self):
        d = self.data
        if not d:
            return {"profile": self.name, "status": "not_saved"}
        return {
            "profile": self.name,
            "identity": d["id"],
            "revision": d["revision"],
            "origins": d["origins"],
            "expires_at": d["expires_at"],
            "status": "expired" if d["expires_at"] <= time.time() else "stored",
            "cookie_count": len(d["storage"].get("cookies", [])),
            "storage_origin_count": len(d["storage"].get("origins", [])),
            "header_origin_count": len(d.get("headers", {})),
            "access": d.get("access", {}),
            "credential_policy": d.get("credential_policy", "legacy_origin"),
            "access_binding_count": len(d.get("access_bindings", {})),
            "http_access_verified": bool(d.get("api_verification", {}).get("probes"))
            and d["api_verification"]["material_hash"] == material_fingerprint(d),
            "verified_probe_count": len(d.get("api_verification", {}).get("probes", [])),
        }

    def sanitize_storage(self, storage):
        granted = set(self.data["origins"])
        hosts = [urlsplit(o).hostname for o in granted]
        return {
            "cookies": [
                c
                for c in storage.get("cookies", [])
                if any(domain_matches(h, c["domain"]) for h in hosts)
                and (c.get("expires", -1) == -1 or c["expires"] > time.time())
            ],
            "origins": [o for o in storage.get("origins", []) if o["origin"] in granted],
        }

    async def new_context(self, browser, **options):
        options["storage_state"] = copy.deepcopy(self.sanitize_storage(self.data["storage"]))
        if self.data.get("user_agent"):
            options["user_agent"] = self.data["user_agent"]
        context = await browser.new_context(**options)
        from .socket_policy import deny_sockets

        try:
            await deny_sockets(context)
        except BaseException:
            await context.close()
            raise
        # sessionStorage is tab-specific. Seed once per origin in each new tab, not on each navigation.
        saved = json.dumps(self.data.get("tab_storage", {}), ensure_ascii=True)
        await context.add_init_script(
            """(() => {
          const state = """
            + saved
            + """;
          const values = state[location.origin];
          if(values && !sessionStorage.getItem('__magic_profile_seeded')) {
            for(const [k,v] of Object.entries(values)) sessionStorage.setItem(k,v);
            sessionStorage.setItem('__magic_profile_seeded','1');
          }
        })()"""
        )
        return context

    async def capture(self, context):
        storage = self.sanitize_storage(await context.storage_state(indexed_db=True))
        tab_storage = copy.deepcopy(self.data.get("tab_storage", {}))
        for page in context.pages:
            for frame in page.frames:
                if frame.url.startswith("http") and self.permits(frame.url):
                    entries = await frame.evaluate(
                        "Object.fromEntries(Object.entries(sessionStorage).filter(([k])=>k!=='__magic_profile_seeded'))"
                    )
                    tab_storage[origin(frame.url)] = entries
        if len(json.dumps([storage, tab_storage]).encode()) > MAX_PROFILE_BYTES:
            raise ValueError("Captured browser state exceeds profile size limit")
        self.data.update(storage=storage, tab_storage=tab_storage)
        self.dirty = True

    def observe_headers(
        self, url, headers, method="GET", body=None, *, allow_rotation=False, body_encoding=None
    ):
        if not self.permits(url):
            return ""
        selected = selected_headers(headers)
        from .arcgis_credentials import encoding_for

        encoding = body_encoding or encoding_for(url, method, body, headers)
        key = observe(
            self, url, selected, method, body, allow_rotation=allow_rotation, body_encoding=encoding
        )
        if selected and self.data.get("credential_policy", "legacy_origin") == "legacy_origin":
            self.data.setdefault("headers", {}).setdefault(origin(url), {}).update(selected)
            self.dirty = True
        return key

    def operation_key(self, url, method="GET", body=None, body_encoding=None):
        # Existing raw-token GET jobs retain their exact, immutable a27 binding.
        # New captures use a secret-free URL and a rotating parameter binding.
        if method == "GET":
            legacy = binding_key(
                self.data["id"], request_context(url, method, body, body_encoding, separate_parameters=False)
            )
            entry = self.data.get("access_bindings", {}).get(legacy)
            if entry is not None and "parameters" not in entry:
                validate(self, legacy, entry)
                return legacy
        return binding_key(self.data["id"], request_context(url, method, body, body_encoding))

    def seed_cookies(self, jar):
        jar.clear()
        for c in self.sanitize_storage(self.data["storage"])["cookies"]:
            if c.get("partitionKey"):
                continue  # HTTP transport cannot reproduce browser partition context.
            domain = c["domain"]
            jar.set_cookie(
                Cookie(
                    0,
                    c["name"],
                    c["value"],
                    None,
                    False,
                    domain,
                    domain.startswith("."),
                    domain.startswith("."),
                    c.get("path", "/"),
                    True,
                    c.get("secure", False),
                    None if c.get("expires", -1) == -1 else int(c["expires"]),
                    c.get("expires", -1) == -1,
                    None,
                    None,
                    {
                        **({"HttpOnly": None} if c.get("httpOnly") else {}),
                        "SameSite": c.get("sameSite", "Lax"),
                    },
                    False,
                )
            )

    def http_headers(self, url, jar, method="GET", body=None, access_binding="", body_encoding=None):
        if not self.permits(url):
            raise ValueError("URL is outside the access profile's origin grants")
        p = urlsplit(url)
        chosen = []
        for c in jar:
            domain = ("." if c.domain_specified else "") + c.domain.lstrip(".")
            path = p.path or "/"
            base = c.path or "/"
            if (
                domain_matches(p.hostname, domain)
                and (not c.secure or p.scheme == "https")
                and not c.is_expired()
                and (path == base or path.startswith(base.rstrip("/") + "/"))
                and not re.search(r"[\r\n;\x00]", c.name + c.value)
            ):
                chosen.append((len(base), c.name + "=" + c.value))
        key = self.operation_key(url, method, body, body_encoding)
        entry = self.data.get("access_bindings", {}).get(key)
        if access_binding and (access_binding != key or not entry):
            raise ValueError("Request differs from its credential binding or binding is unavailable")
        if entry:
            validate(self, key, entry)
            headers = dict(entry["headers"])
        elif self.data.get("credential_policy", "legacy_origin") == "legacy_origin":
            headers = dict(self.data.get("headers", {}).get(origin(url), {}))
        else:
            headers = {}
        # Explicit empty Cookie overrides httpx's less strict host-only cookie matching.
        headers["Cookie"] = "; ".join(v for _, v in sorted(chosen, key=lambda x: -x[0]))
        if self.data.get("user_agent"):
            headers["User-Agent"] = self.data["user_agent"]
        return headers

    def update_http_cookies(self, jar):
        cookies = [c for c in self.data["storage"].get("cookies", []) if c.get("partitionKey")]
        for c in jar:
            cookies.append(
                {
                    "name": c.name,
                    "value": c.value,
                    "domain": ("." if c.domain_specified else "") + c.domain.lstrip("."),
                    "path": c.path or "/",
                    "expires": c.expires if c.expires is not None else -1,
                    "httpOnly": bool(c.has_nonstandard_attr("HttpOnly")),
                    "secure": c.secure,
                    "sameSite": c.get_nonstandard_attr("SameSite", "Lax"),
                }
            )
        self.data["storage"] = self.sanitize_storage({**self.data["storage"], "cookies": cookies})
        self.dirty = True

    def save(self):
        if self.data and self.dirty:
            self.data["revision"] += 1
            raw = json.dumps(self.data, ensure_ascii=True)
            if len(raw.encode()) > MAX_PROFILE_BYTES:
                raise ValueError("Access profile exceeds size limit; previous profile retained")
            atomic_write(self.path, raw)
            self.dirty = False

    def close(self):
        if not self.closed:
            try:
                self.save()
            finally:
                self.closed = True
                self.lock.release()


class PrepareSessionRequest(DiscoveryRequest):
    access_profile: str = Field(pattern=PROFILE_NAME)
    ready_selector: str = Field(min_length=1, max_length=1000)
    browser: Literal["auto", "obscura", "chromium"] = "auto"
    headed: bool = False
    max_seconds: float = Field(default=60, ge=1, le=900)
    lifetime_seconds: int = Field(default=43200, ge=60, le=604800)
    credential_policy: Literal["scoped", "legacy_origin"] = "scoped"
    probes: list[SessionProbe] = Field(default_factory=list, max_length=30)


async def prepare_session(request: PrepareSessionRequest, *, renewal_id=None):
    from .browser_runtime import BrowserRuntime
    from .discovery import Discovery
    from .transport import classify

    if renewal_id is not None and (
        not isinstance(renewal_id, str)
        or len(renewal_id) != 32
        or any(c not in "0123456789abcdef" for c in renewal_id)
        or not request.probes
    ):
        raise ValueError("Invalid browser renewal identity or probe contract")
    profile = ProfileLease(request.access_profile, request.profiles_dir, create=True, allow_expired=True)
    discovery = None
    requests = received = 0
    probe_result = {"requests": 0, "response_bytes": 0, "probes": []}
    response_tasks = set()
    response_error = ""
    candidate_headers = {}
    try:
        granted = sorted(
            {origin(request.url)} | {f"{urlsplit(request.url).scheme}://{h}" for h in request.allowed_hosts}
        )
        if profile.data and profile.data["origins"] != granted:
            raise ValueError("Profile origin grants changed; use a new profile name")
        original = copy.deepcopy(profile.data)
        if profile.data is None:
            profile.data = {
                "schema_version": 1,
                "id": uuid4().hex,
                "revision": 0,
                "origins": granted,
                "storage": {"cookies": [], "origins": []},
                "tab_storage": {},
                "headers": {},
                "expires_at": time.time() + request.lifetime_seconds,
                "access": {},
            }
        profile.data["credential_policy"] = request.credential_policy
        if request.credential_policy == "scoped":
            profile.data["headers"] = {}
        # Resolve/validate all read contracts before opening a browser.
        for probe in request.probes:
            if not profile.permits(probe.url):
                raise ValueError("Session probe outside profile origin grants")
            probe.body(request.requests_dir)
        public_policy = request.model_copy(update={"access_profile": None, "profiles_dir": None})
        discovery = Discovery(public_policy)
        origin_state = profile.data.get("access", {}).get(origin(request.url), {})
        if origin_state.get("native_retry_hold") or origin_state.get("retry_at", 0) > time.time():
            raise ValueError("Session preparation requires origin cooldown")
        async with asyncio.timeout(request.max_seconds) as deadline:
            async with BrowserRuntime(request.browser, headless=not request.headed) as runtime:
                context = await profile.new_context(
                    runtime.browser, service_workers="block", accept_downloads=False
                )
                try:

                    async def route(route):
                        nonlocal requests, response_error
                        req = route.request
                        if (
                            not profile.permits(req.url)
                            or not discovery.transport.in_scope(req.url)
                            or not await discovery.transport.public_address(req.url)
                            or requests + discovery.transport.requests >= request.max_requests
                            or received + discovery.transport.bytes >= request.max_total_bytes
                            or profile.data.get("access", {}).get(origin(req.url), {}).get("retry_at", 0)
                            > time.time()
                            or profile.data.get("access", {})
                            .get(origin(req.url), {})
                            .get("native_retry_hold")
                        ):
                            await route.abort()
                            return
                        if not await discovery.robots_allowed(req.url):
                            await route.abort()
                            return
                        if requests + discovery.transport.requests >= request.max_requests:
                            await route.abort()
                            return
                        requests += 1
                        if request.delay:
                            await asyncio.sleep(request.delay)
                        headers = await req.all_headers()
                        from .arcgis_credentials import encoding_for, separate

                        encoding = encoding_for(req.url, req.method, req.post_data, headers)
                        try:
                            parameters = separate(req.url, req.method, req.post_data, encoding)[2]
                        except ValueError:
                            response_error = "Invalid ArcGIS credential request"
                            await route.abort()
                            return
                        if selected_headers(headers) or parameters:
                            key = profile.operation_key(req.url, req.method, req.post_data, encoding)
                            chosen = [selected_headers(headers), parameters]
                            if key in candidate_headers and candidate_headers[key] != chosen:
                                response_error = "Conflicting credentials observed for one request context"
                                await route.abort()
                                return
                            candidate_headers[key] = chosen
                            profile.observe_headers(
                                req.url,
                                headers,
                                req.method,
                                req.post_data,
                                allow_rotation=True,
                                body_encoding=encoding,
                            )
                        await route.continue_()

                    await context.route("**/*", route)
                    from .worker_policy import new_page

                    page = await new_page(context)
                    documents = {}

                    async def account(response):
                        nonlocal received, response_error
                        try:
                            length = response.headers.get("content-length", "")
                            if length.isdigit() and int(length) > request.max_response_bytes:
                                response_error = "Session browser response exceeds byte limit"
                                return
                            body = await response.body()
                            received += len(body)
                            if (
                                len(body) > request.max_response_bytes
                                or received + discovery.transport.bytes > request.max_total_bytes
                            ):
                                response_error = "Session browser response exceeds byte limit"
                        except Exception:
                            if response.status not in (301, 302, 303, 307, 308):
                                response_error = "Session browser response accounting failed"

                    def document_response(response):
                        if response.request.resource_type == "document":
                            documents[response.url] = response
                        task = asyncio.create_task(account(response))
                        response_tasks.add(task)
                        task.add_done_callback(response_tasks.discard)

                    page.on("response", document_response)
                    page.set_default_timeout(request.timeout * 1000)
                    await page.goto(request.url, wait_until="domcontentloaded")
                    for step in request.actions:
                        target = page.locator(step.selector) if step.selector else None
                        if step.kind in ("click", "fill", "select", "wait_for") and target is None:
                            raise ValueError("Preparation action requires a selector")
                        if step.kind == "fill":
                            purpose = await target.evaluate("el=>[el.type,el.name,el.id].join(' ')")
                            if SECRET.search(purpose) or purpose.startswith("file "):
                                raise ValueError("Use the headed browser for credential/file entry")
                            await target.fill(step.value)
                        elif step.kind == "click":
                            await target.click()
                        elif step.kind == "select":
                            await target.select_option(step.value)
                        elif step.kind == "press":
                            await (target.press(step.value) if target else page.keyboard.press(step.value))
                        elif step.kind == "wait_for":
                            await target.wait_for()
                        elif step.kind == "scroll":
                            await page.mouse.wheel(0, int(step.value or 800))
                    # Let the browser settle its own readiness timeout before the outer
                    # deadline cancels the RPC and closes its context.
                    ready_ms = max(1, (deadline.when() - asyncio.get_running_loop().time() - 0.1) * 1000)
                    await page.locator(request.ready_selector).wait_for(timeout=ready_ms)
                    response = documents.get(page.url)
                    if response is None or not profile.permits(page.url):
                        raise ValueError("Ready page has no scoped HTTP document")
                    kind = classify(
                        response.status, (await page.content())[:2_000_000], "text/html", response.headers
                    )
                    if kind != "accessible":
                        raise ValueError("Ready page still reports " + kind)
                    if response_tasks:
                        await asyncio.gather(*response_tasks)
                    if response_error:
                        raise ValueError(response_error)
                    await profile.capture(context)
                    profile.data["user_agent"] = await page.evaluate("navigator.userAgent")
                    profile.data["expires_at"] = time.time() + request.lifetime_seconds
                    result = {
                        "status": "prepared",
                        "readiness": "http_probes_verified" if request.probes else "selector_observed",
                        "engine": runtime.selected,
                        "capabilities": runtime.notes,
                        "storage": "private_local_file_not_encrypted",
                        **(
                            {"browser_policy": context._magic_policy_notices}
                            if context._magic_policy_notices
                            else {}
                        ),
                    }
                finally:
                    for task in response_tasks:
                        task.cancel()
                    if response_tasks:
                        await asyncio.gather(*response_tasks, return_exceptions=True)
                    await context.close()
                    await context._magic_workers.close()
            # Browser activity has stopped; probes test the exact candidate being committed.
            if request.probes:
                from .session_probe import verify_probes

                probe_result = await verify_probes(
                    request, profile, discovery, requests, received, deadline=deadline.when()
                )
            elif request.credential_policy == "legacy_origin":
                from .file_batch import repaired_states

                profile.data["access"] = repaired_states(profile.data.get("access", {}))
                profile.data["access"] = {k: v for k, v in profile.data["access"].items() if v}
            else:
                profile.data.pop("api_verification", None)
            # Close independent robots transport before committing the profile too.
            await discovery.transport.close()
        # No awaited cleanup remains that could fail after candidate promotion.
        result.update(
            requests=requests + discovery.transport.requests + probe_result["requests"],
            response_bytes=received + discovery.transport.bytes + probe_result["response_bytes"],
            probes=probe_result["probes"],
        )
        if renewal_id is not None:
            profile.data["api_verification"].update(
                renewal_id=renewal_id,
                preparation_metrics={k: result[k] for k in ("requests", "response_bytes")},
            )
        profile.dirty = True
        profile.save()
        return {**profile.metadata(), **result}
    except BaseException as exc:
        # A failed repair never replaces previously usable browser state or clears its access failures.
        if "original" in locals():
            profile.data = original
        profile.dirty = False
        metrics = getattr(exc, "session_metrics", probe_result)
        metrics = {
            "requests": requests + (discovery.transport.requests if discovery else 0) + metrics["requests"],
            "response_bytes": received
            + (discovery.transport.bytes if discovery else 0)
            + metrics["response_bytes"],
        }
        if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit, ValueError)):
            exc.session_metrics = metrics
            raise
        failure = ValueError("Session preparation failed: " + type(exc).__name__)
        failure.session_metrics = metrics
        raise failure from None
    finally:
        profile.close()
        if discovery:
            await discovery.transport.close()
