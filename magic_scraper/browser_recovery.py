"""One anonymous protocol retry, with Chromium owning the document cookies."""

from __future__ import annotations

from contextlib import asynccontextmanager

import httpx

from .worker_policy import new_page

# Keep enforcement headers separate from the bounded, redacted receipt metadata.
_POLICY_HEADERS = (
    "content-security-policy",
    "cross-origin-opener-policy",
    "cross-origin-embedder-policy",
    "cross-origin-resource-policy",
    "permissions-policy",
    "referrer-policy",
    "x-content-type-options",
    "origin-agent-cluster",
)


def render_headers(response: httpx.Response) -> dict[str, str]:
    # HTTPX combines repeated CSP fields as a comma-separated policy list.
    headers = {key: response.headers[key] for key in _POLICY_HEADERS if key in response.headers}
    cookies = response.headers.get_list("set-cookie")
    if cookies:
        headers["set-cookie"] = "\n".join(cookies)
    return headers


async def apply_redirect_cookies(context, url, value):
    """Apply redirect cookies at their issuing URL without navigating to the network."""
    page = await new_page(context)
    try:

        async def local_response(route):
            if route.request.url != url or route.request.resource_type != "document":
                return await route.abort()
            await route.fulfill(
                status=200,
                content_type="text/plain",
                headers={"set-cookie": value, "content-security-policy": "default-src 'none'"},
                body=b"",
            )

        await page.route("**/*", local_response)
        response = await page.goto(url, wait_until="commit", timeout=5000)
        if response is None or response.status != 200:
            raise httpx.TransportError("Could not apply document cookies")
    finally:
        await page.close()


def document_client(timeout):
    # A response can set cookies before HTTPX yields it. Keep the rules and
    # subresource client entirely out of this exchange, including redirects.
    return httpx.AsyncClient(timeout=timeout, follow_redirects=False)


@asynccontextmanager
async def recover_document(documents, url):
    """Use only the browser's cookie state, never HTTPX's rules or subresource cookies."""
    headers = {"user-agent": documents.transport.client.headers["user-agent"]}
    try:
        current = await documents.context.cookies([url])
        if current:
            current.sort(key=lambda c: len(c["path"]), reverse=True)
            headers["cookie"] = "; ".join(c["name"] + "=" + c["value"] for c in current)
    except Exception as exc:
        raise httpx.TransportError("Document cookie state unavailable") from exc

    documents.url = url
    documents.recovery_headers = {}
    documents.http_requests += 1
    documents.requests += 1
    documents.timeout_error = "DocumentResponseTimeoutError"
    async with document_client(documents.transport.policy.timeout) as client:
        async with client.stream("GET", url, headers=headers, follow_redirects=False) as response:
            documents.timeout_error = "DocumentBodyTimeoutError"
            documents.recovery_headers = render_headers(response)
            yield response
