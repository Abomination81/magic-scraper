"""Optional rendered discovery and live JSON capture; no automatic form submission."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from .apis import Candidate
from .urls import normalize_url, safe_url


async def exchange_headers(message, discovery):
    try:
        async with asyncio.timeout(discovery.request.timeout):
            pairs = await message.headers_array()
        return [(item["name"], item["value"]) for item in pairs]
    except Exception as exc:
        from .openapi_links import notice

        notice(discovery, message.url, "openapi_exchange_headers_unavailable:" + type(exc).__name__)
        return []


def ingest_exchange(
    discovery,
    url,
    method,
    status,
    body,
    *,
    request_body="",
    source="",
    action="navigation",
    request_headers=None,
    content_type="",
    response_headers=None,
    exchange_request_headers=None,
):
    from .api_documents import yaml_document, read, DocumentError
    from .api_declarations import inspect_yaml, metadata_marker

    try:
        url = normalize_url(url)
        is_yaml = yaml_document(url, content_type)
        if is_yaml:
            if not (200 <= status < 300 and discovery.transport.in_scope(url)):
                return
            if not inspect_yaml(discovery, body, url, "", hashlib.sha256(body.encode()).hexdigest()):
                return
            try:
                data = read(body, "yaml")
            except DocumentError:
                # A recognized but malformed declaration is still metadata.
                data = metadata_marker(discovery, body, url)
        else:
            try:
                data = json.loads(body)
            except ValueError:
                from .api_declarations import inspect_json_text

                if not (200 <= status < 300 and discovery.transport.in_scope(url)):
                    return
                if not inspect_json_text(discovery, body, url, "", hashlib.sha256(body.encode()).hexdigest()):
                    return
                data = metadata_marker(discovery, body, url)
    except (ValueError, TypeError):
        return
    if not discovery.transport.in_scope(url):
        return
    from .api_declarations import inspect as inspect_contract

    if 200 <= status < 300 and not is_yaml:
        inspect_contract(discovery, data, url, "", hashlib.sha256(body.encode()).hexdigest(), text=body)
    from .arcgis_credentials import separate, encoding_for

    original_url, original_body = url, request_body
    encoding = encoding_for(url, method, request_body, request_headers)
    try:
        url, request_body, parameters, _ = separate(url, method, request_body, encoding)
    except ValueError:
        discovery.capture_incomplete = True
        discovery.defer(original_url, "invalid_arcgis_credential_request")
        return
    # Never advertise an authenticated operation stripped of the profile needed to replay it.
    if parameters and (
        not discovery.transport.profile
        or discovery.transport.profile.data.get("credential_policy") != "scoped"
    ):
        discovery.capture_incomplete = True
        discovery.defer(original_url, "scoped_profile_required_for_arcgis_parameters")
        return
    try:
        payload = request_body if encoding == "form" else json.loads(request_body) if request_body else {}
        valid_payload = bool(request_body) and isinstance(payload, dict)
    except (ValueError, TypeError):
        payload = {}
        valid_payload = False
    if not isinstance(payload, dict):
        payload = {}
    proof = discovery.graph.proof(
        url, "browser_network", action, content_hash=hashlib.sha256(body.encode()).hexdigest()
    )
    source = source or discovery.request.url
    parent = discovery.graph.node("page", source, state="observed")
    op = discovery.add_api(Candidate(url, method, body=payload), source, proof, parent, state="observed")
    if op:
        discovery.catalog.observe(op, data, status, proof)
        binding = ""
        if (
            200 <= status < 300
            and op.response_kind == "records"
            and discovery.transport.profile
            and (request_headers is not None or parameters)
            and not (isinstance(data, dict) and (data.get("errors") or data.get("error")))
        ):
            binding = discovery.transport.profile.observe_headers(
                original_url, request_headers or {}, method, original_body, body_encoding=encoding
            )
            if discovery.transport.profile.data.get("credential_policy", "legacy_origin") == "scoped":
                refs = op.request_shape.setdefault("access_bindings", [])
                if binding not in refs:
                    refs.append(binding)
                    refs.sort()
            else:
                binding = ""  # Legacy origin reuse is explicitly broader than a pinned operation.
        if (
            method == "POST"
            and 200 <= status < 300
            and op.response_kind == "records"
            and valid_payload
            and not (isinstance(data, dict) and (data.get("errors") or data.get("error")))
        ):
            from .request_templates import save_request

            try:
                op.request_ref = save_request(
                    url, method, payload, discovery.request.requests_dir, body_encoding=encoding
                )
                from .captures import record_capture
                from .apis import record_summary

                record_capture(
                    discovery,
                    op,
                    source,
                    action,
                    proof,
                    hashlib.sha256(body.encode()).hexdigest(),
                    record_summary(data),
                    access_binding=binding,
                )
            except ValueError:
                discovery.capture_incomplete = True
                discovery.defer(url, "request_template_unavailable")
    from .openapi_links import observe, usable_missing_response

    if 200 <= status < 300 or usable_missing_response(
        status,
        body,
        [
            *(response_headers.items() if isinstance(response_headers, dict) else response_headers or []),
            ("content-type", content_type),
        ],
    ):
        observe(
            discovery,
            original_url,
            method,
            status,
            body,
            request_body=original_body,
            request_headers=exchange_request_headers
            if exchange_request_headers is not None
            else request_headers,
            response_headers=response_headers,
            ingress="har" if action == "har_import" else "browser",
        )
    return op


def import_har(discovery, path: Path):
    if path.stat().st_size > 50_000_000:
        raise ValueError("HAR exceeds 50 MB import limit")
    data = json.loads(path.read_text())
    entries = data.get("log", {}).get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ValueError("Expected HAR log.entries array")
    for entry in entries[:2000]:
        req, res = entry.get("request", {}), entry.get("response", {})
        content = res.get("content", {})
        if content.get("encoding") == "base64":
            import base64

            try:
                body = base64.b64decode(content.get("text", ""), validate=True).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                continue
        else:
            body = content.get("text", "")
        if len(body) <= discovery.request.max_response_bytes:
            ingest_exchange(
                discovery,
                req.get("url", ""),
                req.get("method", "GET"),
                res.get("status", 0),
                body,
                request_body=req.get("postData", {}).get("text", ""),
                action="har_import",
                content_type=content.get("mimeType", ""),
                exchange_request_headers=[(h["name"], h["value"]) for h in req.get("headers", [])],
                response_headers=[(h["name"], h["value"]) for h in res.get("headers", [])],
            )
    if len(entries) > 2000:
        discovery.defer(discovery.request.url, "har_entry_limit")


async def chromium_capture(discovery, target, mode="chromium"):
    from .browser_runtime import BrowserRuntime

    request = discovery.request
    tasks = set()
    active_action = "navigation"
    async with BrowserRuntime(mode) as runtime:
        browser = runtime.browser
        discovery.transport.engines.add(runtime.selected)
        discovery.warnings.extend(runtime.notes)
        context = await discovery.transport.browser_context(browser, service_workers="block")

        def socket_notice(reason, url):
            discovery.capture_incomplete = True
            discovery.defer(url, reason)

        context._magic_sockets.notice = socket_notice
        try:

            async def route_handler(route):
                req = route.request
                if req.url.startswith(("data:", "blob:")):
                    await route.continue_()
                    return
                if (
                    not discovery.transport.in_scope(req.url)
                    or not await discovery.transport.public_address(req.url)
                    or discovery.transport.requests >= request.max_requests
                    or discovery.transport.bytes >= request.max_total_bytes
                    or discovery.transport.access_gate(req.url, req.method, req.post_data)
                ):
                    discovery.defer(req.url, "browser_scope_or_request_limit")
                    await route.abort()
                    return
                if not await discovery.robots_allowed(req.url):
                    discovery.defer(req.url, "browser_robots_disallow")
                    await route.abort()
                    return
                if discovery.transport.requests >= request.max_requests:
                    discovery.defer(req.url, "browser_request_limit")
                    await route.abort()
                    return
                discovery.transport.requests += 1
                await route.continue_()

            await context.route("**/*", route_handler)
            from .worker_policy import new_page

            page = await new_page(context)
            page.set_default_timeout(request.timeout * 1000)

            async def collect(response, action):
                try:
                    if response.request.resource_type not in ("xhr", "fetch"):
                        return
                    from .api_documents import yaml_document

                    content_type = response.headers.get("content-type", "")
                    if "json" not in content_type and not yaml_document(response.url, content_type):
                        return
                    length = response.headers.get("content-length", "")
                    if length.isdigit() and int(length) > request.max_response_bytes:
                        discovery.defer(response.url, "browser_response_byte_limit")
                        return
                    body = await response.text()
                    size = len(body.encode())
                    discovery.transport.bytes += size
                    if (
                        size > request.max_response_bytes
                        or discovery.transport.bytes > request.max_total_bytes
                    ):
                        discovery.defer(response.url, "browser_response_byte_limit")
                        return
                    ingest_exchange(
                        discovery,
                        response.url,
                        response.request.method,
                        response.status,
                        body,
                        request_body=response.request.post_data or "",
                        request_headers=await response.request.all_headers(),
                        source=page.url,
                        action=action,
                        content_type=content_type,
                        response_headers=await exchange_headers(response, discovery),
                        exchange_request_headers=await exchange_headers(response.request, discovery),
                    )
                except Exception as exc:
                    discovery.warnings.append(
                        {"url": safe_url(response.url), "reason": f"capture:{type(exc).__name__}"}
                    )

            def on_response(response):
                task = asyncio.create_task(collect(response, active_action))
                tasks.add(task)
                task.add_done_callback(tasks.discard)

            page.on("response", on_response)
            async with asyncio.timeout(request.timeout * 2 + len(request.actions) * request.timeout):
                await page.goto(target, wait_until="load")
                for index, step in enumerate(request.actions if target == request.url else []):
                    active_action = f"action:{index}:{step.kind}"
                    locator = page.locator(step.selector) if step.selector else None
                    if step.kind in ("click", "fill", "select", "wait_for") and locator is None:
                        raise ValueError(f"{step.kind} requires selector")
                    if step.kind == "click":
                        await locator.click()
                    elif step.kind == "fill":
                        await locator.fill(step.value)
                    elif step.kind == "select":
                        await locator.select_option(step.value)
                    elif step.kind == "press":
                        if locator:
                            await locator.press(step.value)
                        else:
                            await page.keyboard.press(step.value)
                    elif step.kind == "wait_for":
                        await locator.wait_for()
                    elif step.kind == "scroll":
                        await page.mouse.wheel(0, int(step.value or 800))
                try:
                    await page.wait_for_load_state("networkidle", timeout=min(2500, request.timeout * 1000))
                except Exception:
                    discovery.warnings.append(
                        {"url": safe_url(page.url), "reason": "network_did_not_become_idle"}
                    )
                if tasks:
                    await asyncio.gather(*list(tasks))
                for frame in page.frames:
                    if frame.url.startswith("http") and discovery.transport.in_scope(frame.url):
                        html = await frame.content()
                        size = len(html.encode())
                        discovery.transport.bytes += size
                        if (
                            size > request.max_response_bytes
                            or discovery.transport.bytes > request.max_total_bytes
                        ):
                            discovery.defer(frame.url, "browser_dom_byte_limit")
                            continue
                        proof = discovery.graph.proof(
                            frame.url, "chromium_dom", content_hash=hashlib.sha256(html.encode()).hexdigest()
                        )
                        node = discovery.graph.node(
                            "page", frame.url, state="observed", evidence=proof, rendered=True
                        )
                        discovery.inspect_html(html, frame.url, 0, node)
        finally:
            for task in list(tasks):
                task.cancel()
            if tasks:
                await asyncio.gather(*list(tasks), return_exceptions=True)
            try:
                await discovery.transport.capture_profile(context)
            finally:
                await context.close()
                await context._magic_workers.close()
    discovery.warnings.append(
        {"reason": "browser_byte_meter_counts_captured_json_dom_and_socket_payloads_only"}
    )


async def capture(discovery, target=None):
    target = target or discovery.request.url
    mode = discovery.request.browser
    if not discovery.transport.in_scope(target) or not await discovery.robots_allowed(target):
        discovery.defer(target, "browser_scope_or_robots_disallow")
        return
    try:
        await chromium_capture(discovery, target, mode)
    except Exception as exc:
        from .browser_runtime import error_detail

        discovery.warnings.append(
            {"reason": f"{mode}:{type(exc).__name__}", "detail": error_detail(exc, 160)}
        )
        discovery.defer(target, "browser_unavailable_or_failed")
