"""Bounded, scoped HTTP observations. Redirects are checked before following."""

from __future__ import annotations

import asyncio
import hashlib
import random
import re
import socket
import time
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
import httpx

from .models import DiscoveryRequest, Observation
from .page_refresh import PageRefresh
from .urls import fetch_url, normalize_url, origin, private_host, safe_url
from .access import AccessController
from .sessions import ProfileLease


def _challenge_markup(low: str) -> bool:
    if "a verificar que não é um robô" in low and re.search(
        r"<h1\b[^>]*>\s*a verificar o seu browser\b", low
    ):
        return True
    if (
        "continue shopping" in low
        and re.search(
            r"<h[1-6]\b[^>]*>\s*(?:click the button below to continue shopping|"
            r'to continue, please click the [“"]continue shopping[”"] button below\.?)\s*</h[1-6]>',
            low,
        )
        and re.search(r"<button\b[^>]*>\s*continue shopping\s*</button>", low)
    ):
        return True
    if ("just a moment" in low and ("cf_chl" in low or "challenge-platform" in low)) or any(
        x in low for x in ("verify you are human", "checking your browser before accessing", "px-captcha")
    ):
        return True
    return "making sure you" in low and bool(
        re.search(
            r"<(?:title|h1)\b[^>]*>\s*making sure you(?:['’]|&apos;|&#(?:39|x27);)re not a bot[!.]?\s*</(?:title|h1)>",
            low,
        )
    )


def _denial_frame(body: str) -> bool:
    """Only the iframe's own context determines whether it is a quoted example."""
    from bs4 import BeautifulSoup

    document = BeautifulSoup(body, "html.parser")
    samples = ("code", "pre", "template", "textarea", "title", "script", "style", "xmp")
    for frame in document.find_all("iframe"):
        if frame.find_parent(samples) or frame.find(True):
            continue
        if re.fullmatch(
            r"request unsuccessful\.\s+incapsula incident id:\s*[\d-]+", frame.get_text(strip=True), re.I
        ):
            return True
    return False


def classify(status: int | None, body: str, content_type: str, headers=None) -> str:
    if status is None:
        return "network_error"
    if status == 429:
        return "rate_limited"
    if status in (401, 511):
        return "authentication_required"
    if status in (404, 410):
        return "not_found"
    low = body.lower()
    if (headers or {}).get("cf-mitigated", "").lower() == "challenge":
        return "challenge"
    # HTML quoted inside a JSON value or a CSV field is data, not a page.
    html = "html" in content_type.lower() or ("<html" in low and low.lstrip("\ufeff \t\r\n").startswith("<"))
    if html and "incapsula incident id" in low and "<iframe" in low and _denial_frame(body):
        return "forbidden"
    if html and _challenge_markup(low):
        if not any(tag in low for tag in ("<code", "<pre", "<template")):
            return "challenge"
        from bs4 import BeautifulSoup

        document = BeautifulSoup(body, "html.parser")
        for sample in document.find_all(["code", "pre", "template"]):
            sample.decompose()
        if _challenge_markup(str(document).lower()):
            return "challenge"
    if status == 403:
        return "forbidden"
    if status >= 500:
        return "server_error"
    if status >= 400:
        return "http_error"
    if "html" in content_type and re.search(r"<input\b[^>]*type=[\"\x27]?password\b", low):
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(body, "html.parser")
        title = soup.title.get_text(" ", strip=True).lower() if soup.title else ""
        if re.search(r"\b(sign in|log in|login|authentication required)\b", title):
            return "authentication_required"
    if any(x in low for x in ("<title>404", "<h1>page not found", "<title>page not found")):
        return "soft_404"
    if "unexpected server error" in low or ("tableau" in low and "unexpected error" in low):
        # Tableau's healthy bootstrap HTML contains a hidden error dialog.
        # Error strings inside scripts or explicitly hidden templates aren't failures.
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(body, "html.parser")
        css = "\n".join(tag.get_text() for tag in soup.find_all("style"))
        for selectors, rules in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
            if re.search(r"(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", rules, re.I):
                for selector in selectors.split(","):
                    selector = selector.strip()
                    if re.fullmatch(r"[.#][\w-]+", selector):
                        for tag in soup.select(selector):
                            tag.decompose()
        for tag in list(soup.find_all(True)):
            if tag.attrs is None:
                continue
            if (
                tag.name in ("script", "style", "template")
                or tag.has_attr("hidden")
                or re.search(r"(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", tag.get("style", ""), re.I)
            ):
                tag.decompose()
        visible = soup.get_text(" ", strip=True).lower()
        if "unexpected server error" in visible or ("tableau" in low and "unexpected error" in visible):
            return "application_error"
    return "accessible"


class _RulesTrace:
    """Keep only the active or failed HTTPX operation for one rules attempt."""

    _errors = {
        "connection.connect_tcp": "RulesTcpTimeoutError",
        "connection.start_tls": "RulesTlsTimeoutError",
        "proxy.start_tls": "RulesTlsTimeoutError",
        "http11.send_request_headers": "RulesSendTimeoutError",
        "http11.send_request_body": "RulesSendTimeoutError",
        "http11.receive_response_headers": "RulesAwaitHeadersTimeoutError",
        "http11.receive_response_body": "RulesBodyTimeoutError",
    }
    timeout_error = "TimeoutError"

    async def __call__(self, name: str, info: dict) -> None:
        # HTTPcore emits response_closed during cancellation. Ignore cleanup and all payloads.
        operation, _, event = name.rpartition(".")
        if operation in self._errors:
            self.timeout_error = self._errors[operation] if event in ("started", "failed") else "TimeoutError"


class Transport:
    def __init__(self, request: DiscoveryRequest, *, client: httpx.AsyncClient | None = None, profile=None):
        self.policy = request
        self.native = None
        self.owns_profile = profile is None
        self.profile = profile or (
            ProfileLease(request.access_profile, request.profiles_dir) if request.access_profile else None
        )
        self.access = AccessController(self.profile.data.get("access") if self.profile else None)
        self.closed = False
        self.hosts = {urlsplit(u).netloc for u in [request.url, *request.seed_urls]} | set(
            request.allowed_hosts
        )
        self.client = client or httpx.AsyncClient(
            timeout=request.timeout,
            follow_redirects=False,
            headers={"User-Agent": "MagicScraper/3.0 (+bounded discovery)"},
            limits=httpx.Limits(max_connections=4),
        )
        self.owns_client = client is None
        if self.profile:
            self.profile.seed_cookies(self.client.cookies.jar)
        self.requests = 0
        self.bytes = 0
        self.cache: dict[str, Observation] = {}
        self._revalidation: PageRefresh | None = None
        self.dns: dict[str, bool] = {}
        self.dns_errors: dict[str, str] = {}
        self._dns_locks: dict[str, asyncio.Lock] = {}
        self.next_request: dict[str, float] = {}
        self._local_spacing: dict[str, float] = {}
        self._network_backoff: dict[str, float] = {}
        self.failures: dict[str, int] = {}
        self.engines = {"httpx"}
        self.socket_events = []
        self.collection_deadline: asyncio.Timeout | None = None

    def enable_revalidation(self) -> None:
        if self._revalidation is None:
            self._revalidation = PageRefresh()

    def revalidation_stats(self) -> dict[str, int | bool]:
        return self._revalidation.stats() if self._revalidation else {"enabled": False}

    def _remaining_bytes(self) -> int:
        reused = self._revalidation.reused_bytes if self._revalidation else 0
        return self.policy.max_total_bytes - self.bytes - reused

    def _retry_window(self, delay: float) -> bool:
        # Preserve the original failure if a second full attempt would be
        # cancelled by the enclosing page deadline, losing its diagnostics.
        end = self.collection_deadline.when() if self.collection_deadline else None
        return end is None or asyncio.get_running_loop().time() + delay + self.policy.timeout < end

    def network_retry_fits(self, url: str) -> bool:
        """Check the local backoff immediately after a network failure."""
        host = urlsplit(url).netloc
        deadline = self.next_request.get(host, 0)
        delay = max(0, deadline - time.monotonic())
        return delay <= self.policy.timeout and self._retry_window(delay)

    def in_scope(self, url: str) -> bool:
        try:
            return urlsplit(normalize_url(url)).netloc in self.hosts and (
                not self.profile or self.profile.permits(url)
            )
        except ValueError:
            return False

    def access_gate(self, url, method="GET", body=None, body_encoding=None):
        operation = self.operation_key(url, method, body, body_encoding)
        return self.access.gate(url, operation)

    def operation_key(self, url, method="GET", body=None, body_encoding=None):
        if self.native:
            return self.native.operation_key(
                url, method, body, **({"body_encoding": body_encoding} if body_encoding else {})
            )
        return self.profile.operation_key(url, method, body, body_encoding) if self.profile else ""

    async def public_address(self, url: str) -> bool:
        host = urlsplit(url).hostname or ""
        if self.policy.allow_private:
            return True
        if private_host(host):
            return False
        if host in self.dns:
            return self.dns[host]
        # One result per host keeps the address decision and its evidence together.
        async with self._dns_locks.setdefault(host, asyncio.Lock()):
            if host in self.dns:
                return self.dns[host]
            try:
                records = await asyncio.wait_for(
                    asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM),
                    timeout=self.policy.timeout,
                )
            except TimeoutError:
                self.dns_errors[host] = "timeout"
            except socket.gaierror as exc:
                self.dns_errors[host] = {
                    socket.EAI_AGAIN: "temporary_failure",
                    socket.EAI_NONAME: "name_not_found",
                }.get(exc.errno, "resolver_error")
            except OSError:
                self.dns_errors[host] = "resolver_error"
            else:
                if records:
                    self.dns[host] = all(not private_host(r[4][0]) for r in records)
                    return self.dns[host]
                self.dns_errors[host] = "no_addresses"
            self.dns[host] = False
            return False

    async def get(self, url: str, *, refresh: bool = False) -> Observation:
        return await self.request("GET", url, refresh=refresh)

    async def request(
        self,
        method,
        url,
        *,
        json_body=None,
        body_encoding=None,
        refresh=True,
        read_only=False,
        retry_attempts=2,
        follow_redirects=True,
        idempotency_header="",
        idempotency_key="",
        access_binding="",
        retain_bytes=False,
        hx_request=False,
        document_client=None,
    ) -> Observation:
        if method not in ("GET", "POST") or (method == "POST" and not read_only):
            raise ValueError("Transport supports GET and explicitly read-only POST")
        if body_encoding not in (None, "json", "form"):
            raise ValueError("Unsupported request body encoding")
        if body_encoding == "form":
            from .arcgis_credentials import separate

            separate(url, method, json_body, body_encoding)
        if retry_attempts not in (1, 2) or idempotency_header not in (
            "",
            "Idempotency-Key",
            "X-Idempotency-Key",
        ):
            raise ValueError("Unsupported request retry/idempotency policy")
        if idempotency_header and (method != "POST" or not re.fullmatch(r"[a-f0-9]{64}", idempotency_key)):
            raise ValueError("Idempotency headers require a bound POST request key")
        requested = normalize_url(url)
        current = fetch_url(requested)
        operation = self.operation_key(current, method, json_body, body_encoding)
        if self.native and operation:
            follow_redirects = False
        # Validate a pinned context before gates/caches or any network request.
        if access_binding:
            self.credential_headers(current, method, json_body, access_binding, body_encoding)
        blocked = self.access.gate(current, operation)
        if blocked:
            return Observation(
                requested_url=requested,
                url=current,
                state=blocked,
                error="Access controller requires cooldown or profile repair",
            )
        use_memory = method == "GET" and document_client is None and self._revalidation is None
        if use_memory and not refresh and current in self.cache:
            return self.cache[current].model_copy(update={"requested_url": requested})
        redirects = []
        seen = set()
        for _ in range(6):
            # Only retries of this hop can share response evidence.
            result = Observation(requested_url=requested, url=current)
            if current in seen:
                result.state, result.error = "redirect_loop", "Repeated redirect target"
                break
            seen.add(current)
            if not self.in_scope(current):
                result.state, result.error = "out_of_scope", "Redirect or resource is outside allowed hosts"
                break
            if not await self.public_address(current):
                result.state = "address_rejected"
                result.error = self.dns_errors.get(
                    urlsplit(current).hostname, "Restricted address; no request sent"
                )
                break
            operation = self.operation_key(current, method, json_body, body_encoding)
            if access_binding:
                self.credential_headers(current, method, json_body, access_binding, body_encoding)
            blocked = self.access.gate(current, operation)
            if blocked:
                result.state, result.error = blocked, "Access controller requires cooldown or profile repair"
                break
            host = urlsplit(current).netloc
            if self.failures.get(host, 0) >= 3:
                result.state, result.error = (
                    "circuit_open",
                    "Three consecutive network/server failures for this host",
                )
                break
            for attempt in range(retry_attempts):
                if self.requests >= self.policy.max_requests or self._remaining_bytes() <= 0:
                    if not attempt:
                        result.state, result.error = "budget_exhausted", "Request or byte budget reached"
                    break
                delay = max(0, self.next_request.get(host, 0) - time.monotonic())
                # If a retry cannot finish, retain this hop's actual HTTP response or error.
                if attempt and (delay > self.policy.timeout or not self._retry_window(delay)):
                    break
                if delay > self.policy.timeout:
                    if self._network_backoff.get(host) == self.next_request[host]:
                        result.state, result.error = "network_error", "NetworkBackoffError"
                        break
                    if self._local_spacing.get(host) == self.next_request[host]:
                        result.state, result.error = "network_error", "RequestSpacingError"
                        break
                    result.state, result.error = (
                        "rate_limited",
                        "Retry-After exceeds this request time budget",
                    )
                    break
                if delay:
                    await asyncio.sleep(delay)
                    if self.requests >= self.policy.max_requests or self._remaining_bytes() <= 0:
                        if not attempt:
                            result.state, result.error = "budget_exhausted", "Request or byte budget reached"
                        break
                    if attempt and not self._retry_window(0):
                        break
                if delay or attempt:
                    # Another in-flight request may have established a hold while we waited.
                    if blocked := self.access.gate(current, operation):
                        if not attempt:
                            result.state, result.error = (
                                blocked,
                                "Access controller requires cooldown or profile repair",
                            )
                        break
                self.requests += 1
                if self.native:
                    self.native.attempted(
                        current,
                        method,
                        json_body,
                        **({"body_encoding": body_encoding} if body_encoding else {}),
                    )
                self._network_backoff.pop(host, None)
                self.next_request[host] = time.monotonic() + self.policy.delay
                self._local_spacing[host] = self.next_request[host]
                reading_response = None
                rules_trace = None
                try:
                    sent_url, sent_body, sent_headers = self.credential_request(
                        current, method, json_body, access_binding, body_encoding
                    )
                    if sent_url != current or sent_body != json_body:
                        follow_redirects = False
                    client = document_client if document_client is not None else self.client
                    if (
                        self.owns_client
                        and document_client is None
                        and method == "GET"
                        and sent_url == origin(sent_url) + "/robots.txt"
                    ):
                        rules_trace = _RulesTrace()
                    validation = None
                    if (
                        self._revalidation is not None
                        and document_client is None
                        and self.policy.browser == "off"
                        and not self.policy.access_profile
                        and self.profile is None
                        and self.native is None
                        and method == "GET"
                        and not (hx_request or access_binding or sent_headers or redirects)
                        and json_body is None
                        and sent_body is None
                        and body_encoding is None
                        and sent_url == requested
                    ):
                        validation = await self._revalidation.prepare(
                            client, sent_url, min(self.policy.max_response_bytes, self._remaining_bytes())
                        )
                    async with asyncio.timeout(self.policy.timeout):
                        async with client.stream(
                            method,
                            sent_url,
                            follow_redirects=False,
                            **({"extensions": {"trace": rules_trace}} if rules_trace else {}),
                            headers={
                                **sent_headers,
                                **(validation.headers if validation else {}),
                                **(
                                    {"HX-Request": "true"}
                                    if hx_request and method == "GET" and not redirects
                                    else {}
                                ),
                                **({idempotency_header: idempotency_key} if idempotency_header else {}),
                            },
                            **(
                                {"data" if body_encoding == "form" else "json": sent_body}
                                if method == "POST"
                                else {}
                            ),
                        ) as response:
                            reading_response = response
                            chunks = bytearray()
                            cap = min(self.policy.max_response_bytes, self._remaining_bytes())
                            truncated = False
                            try:
                                async for chunk in response.aiter_bytes():
                                    available = cap - len(chunks)
                                    chunks.extend(chunk[: max(0, available)])
                                    if len(chunk) > available:
                                        truncated = True
                                        break
                            finally:
                                # Charge even interrupted reads, bounded by what other readers left.
                                remaining = max(0, self._remaining_bytes())
                                if len(chunks) > remaining:
                                    del chunks[remaining:]
                                    truncated = True
                                self.bytes += len(chunks)
                            raw_bytes = bytes(chunks)
                            binary_magic = raw_bytes.startswith(
                                (
                                    b"PK\x03\x04",
                                    b"PAR1",
                                    b"%PDF-",
                                    b"\x1f\x8b",
                                    b"\x89PNG\r\n\x1a\n",
                                    b"\xff\xd8\xff",
                                    b"GIF87a",
                                    b"GIF89a",
                                    b"Rar!\x1a\x07",
                                    b"7z\xbc\xaf\x27\x1c",
                                )
                            ) or (
                                not raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff"))
                                and b"\x00" in raw_bytes[:4096]
                            )
                            body = (
                                ""
                                if (retain_bytes and binary_magic)
                                else chunks.decode(response.encoding or "utf-8", errors="replace")
                            )
                            headers = {
                                k: v
                                for k, v in response.headers.items()
                                if k.lower()
                                in (
                                    "content-type",
                                    "content-disposition",
                                    "location",
                                    "link",
                                    "etag",
                                    "last-modified",
                                    "retry-after",
                                    "cf-mitigated",
                                )
                            }
                            result = Observation(
                                requested_url=requested,
                                url=current if sent_url != current else str(response.url),
                                status_code=response.status_code,
                                headers=headers,
                                body=body,
                                body_bytes=raw_bytes if retain_bytes else b"",
                                size=len(chunks),
                                content_hash=hashlib.sha256(chunks).hexdigest(),
                                truncated=truncated,
                                state="truncated"
                                if truncated
                                else classify(
                                    response.status_code, body, headers.get("content-type", ""), headers
                                ),
                            )
                            from .openapi_exchange_state import header_pairs

                            try:
                                result.request_header_pairs = header_pairs(response.request.headers)
                                result.response_header_pairs = header_pairs(response.headers)
                            except ValueError:
                                # Bounded runtime-expression metadata is optional; unavailable values
                                # remain unresolved without changing the actual HTTP observation.
                                result.request_header_pairs = []
                                result.response_header_pairs = []
                    reading_response = None
                    if validation is not None:
                        await self._revalidation.finish(
                            validation,
                            response,
                            result,
                            b"" if binary_magic else raw_bytes,
                            retain_bytes,
                            self._remaining_bytes(),
                        )
                    self.failures[host] = self.failures.get(host, 0) + 1 if result.status_code >= 500 else 0
                except (httpx.HTTPError, TimeoutError) as exc:
                    reason = type(exc).__name__
                    if isinstance(exc, TimeoutError) and document_client is not None:
                        reason = getattr(document_client, "timeout_error", reason)
                    elif (
                        rules_trace is not None
                        and isinstance(exc, (TimeoutError, httpx.TimeoutException))
                        and rules_trace.timeout_error != "TimeoutError"
                    ):
                        reason = rules_trace.timeout_error
                    failed_response = getattr(document_client, "failed_body_response", None)
                    if reading_response is not None:
                        policy_headers = {
                            name: reading_response.headers[name]
                            for name in ("retry-after", "cf-mitigated")
                            if name in reading_response.headers
                        }
                        failed_response = reading_response.status_code, policy_headers
                    if failed_response is not None:
                        status, headers = failed_response
                        state = classify(status, "", "", headers)
                        if state in ("authentication_required", "forbidden", "challenge", "rate_limited"):
                            result = Observation(
                                requested_url=requested,
                                url=current,
                                status_code=status,
                                incomplete_status_code=status,
                                headers=headers,
                                state=state,
                                error=reason,
                            )
                            self.failures[host] = 0
                            # Apply the access hold below without retrying even a 429.
                            break
                    self.failures[host] = self.failures.get(host, 0) + 1
                    result = Observation(
                        requested_url=requested,
                        url=current,
                        state="network_error",
                        error=reason,
                        incomplete_status_code=failed_response[0] if failed_response is not None else None,
                    )
                retryable = result.state in ("network_error", "server_error", "rate_limited")
                if "retry-after" in result.headers:
                    try:
                        raw = result.headers["retry-after"]
                        retry_delay = (
                            float(raw)
                            if raw.isdigit()
                            else parsedate_to_datetime(raw).timestamp() - time.time()
                        )
                    except (ValueError, TypeError, OverflowError):
                        retry_delay = 1
                    deadline = time.monotonic() + max(0, retry_delay)
                    if deadline >= self.next_request.get(host, 0):
                        self._network_backoff.pop(host, None)
                        self.next_request[host] = deadline
                elif retryable:
                    deadline = time.monotonic() + 0.1 * (attempt + 1) + random.random() * 0.1
                    if deadline >= self.next_request.get(host, 0):
                        self.next_request[host] = deadline
                        if result.state == "network_error":
                            self._network_backoff[host] = deadline
                if not retryable:
                    break
            if result.status_code in (301, 302, 303, 307, 308) and result.headers.get("location"):
                if not follow_redirects:
                    if self.native and operation:
                        result.state = "native_redirect_requires_new_contract"
                    break
                if method == "POST":
                    result.state, result.error = (
                        "post_redirect_requires_new_recipe",
                        "POST redirects require a new explicit endpoint contract",
                    )
                    break
                redirects.append(current)
                try:
                    current = fetch_url(normalize_url(result.headers["location"], current))
                except ValueError:
                    result.state, result.error = "invalid_redirect", "Redirect is not a supported HTTP URL"
                    break
                continue
            break
        else:
            result.state, result.error = "redirect_limit", "More than five redirects"
        result.redirects = redirects
        if result.state == "server_error" and "retry-after" in result.headers:
            # The cooldown is independent of whether another attempt was available.
            self.access.observe(result.url, "rate_limited", result.headers, operation=operation)
        self.access.observe(result.url, result.state, result.headers, operation=operation)
        if use_memory:
            self.cache[fetch_url(requested)] = result
        return result

    async def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            if self.profile:
                try:
                    self.profile.update_http_cookies(self.client.cookies.jar)
                    if self.owns_profile:
                        self.profile.data["access"] = self.access.states
                finally:
                    if self.owns_profile:
                        self.profile.close()
        finally:
            if self.owns_client:
                await self.client.aclose()

    def credential_headers(self, url, method="GET", body=None, access_binding="", body_encoding=None):
        if self.native:
            if access_binding and access_binding != self.native.binding:
                raise ValueError("Native request uses another operation binding")
            return self.native.headers(
                self.profile,
                url,
                self.client.cookies.jar,
                method,
                body,
                **({"body_encoding": body_encoding} if body_encoding else {}),
            )
        if access_binding and not self.profile:
            raise ValueError("Credential binding requires its access profile")
        return (
            self.profile.http_headers(
                url, self.client.cookies.jar, method, body, access_binding, body_encoding
            )
            if self.profile
            else {}
        )

    def credential_request(self, url, method="GET", body=None, access_binding="", body_encoding=None):
        from .credentials import validate
        from .arcgis_credentials import apply

        headers = self.credential_headers(url, method, body, access_binding, body_encoding)
        operation = self.operation_key(url, method, body, body_encoding)
        entry = self.profile.data.get("access_bindings", {}).get(operation) if self.profile else None
        parameters = []
        if entry:
            validate(self.profile, operation, entry)
            parameters = (
                self.native.parameters(self.profile, url, method, body, body_encoding)
                if self.native
                else entry.get("parameters", [])
            )
        if parameters:
            url, body = apply(url, method, body, body_encoding or "json", parameters)
        return url, body, headers

    async def browser_context(self, browser, **options):
        from .socket_policy import install

        if self.profile:
            context = await self.profile.new_context(browser, **options)
        else:
            context = await browser.new_context(**options)
        try:
            await install(context, self)
            return context
        except BaseException:
            await context.close()
            raise

    async def capture_profile(self, context):
        if self.profile:
            await self.profile.capture(context)
            self.profile.seed_cookies(self.client.cookies.jar)

    def stats(self):
        return {
            **({"socket_policy": self.socket_events} if self.socket_events else {}),
            **({"native_access": self.native.report()} if self.native else {}),
            "requests": self.requests,
            "response_bytes": self.bytes,
            "allowed_hosts": sorted(self.hosts),
            "engines": sorted(self.engines),
            "access": self.access.report(),
            "access_profile": self.profile.metadata() if self.profile else None,
        }


def report_observation(observation: Observation) -> dict:
    result = observation.model_dump()
    if observation.incomplete_status_code is not None:
        result["incomplete_status_code"] = observation.incomplete_status_code
    result["requested_url"] = safe_url(result["requested_url"])
    result["url"] = safe_url(result["url"])
    result["redirects"] = [safe_url(u) for u in result["redirects"]]
    if "location" in result["headers"]:
        result["headers"]["location"] = safe_url(result["headers"]["location"])
    return result
