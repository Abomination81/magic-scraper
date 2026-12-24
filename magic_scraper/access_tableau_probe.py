"""Correlate failed probe requests when the publisher SDK leaves its promise pending."""

import asyncio
import json
from urllib.parse import urlsplit


class FieldProbeMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.active_field_probe = ""
        self.field_probe_requests = {}

    async def route(self, route):
        command = urlsplit(route.request.url).path.rsplit("/", 1)[-1]
        if self.active_field_probe and command in {"categorical-filter", "select-by-value", "get-selection"}:
            self.field_probe_requests[route.request] = self.active_field_probe
        return await super().route(route)

    async def account(self, request):
        await super().account(request)
        token = self.field_probe_requests.pop(request, None)
        if not token or self.active_field_probe != token:
            return
        try:
            async with asyncio.timeout(min(self.timeout, 5)):
                response = await request.response()
                if response is None or response.status < 400:
                    return
                code = "probe_http_" + str(response.status)
                # Read only a failed command's small error envelope; never retain its
                # message, connection details, or record values.
                size = (await request.sizes())["responseBodySize"]
                if size <= min(self.policy.max_response_bytes, 64_000):
                    body = await response.body()
                    if len(body) <= 64_000:
                        try:
                            error = json.loads(body)
                            if (
                                isinstance(error, dict)
                                and error.get("errorResponseType") == "DataSourceConnectionAttempt"
                            ):
                                code = "datasource_connection_attempt_failed"
                        except (ValueError, TypeError):
                            pass
                await self.page.evaluate(
                    "({token,code,status})=>{const p=window.__magicTableau?.fieldProbe;"
                    "if(p?.token===token&&p.reject)p.reject({errorCode:code,httpStatus:status,permission:status===401||status===403});}",
                    {"token": token, "code": code, "status": response.status},
                )
        except Exception:
            # The normal API/whole-run deadlines still stop an unconfirmed probe.
            return
