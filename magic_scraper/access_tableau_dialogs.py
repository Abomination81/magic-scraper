"""Inspect Tableau's actual viewer/dialog models, never export a dataset."""

import asyncio
import hashlib
import json
import re
from urllib.parse import urlsplit

from .access_dialog_ui import DIALOG_INVENTORY, download_route
from .access_paths import make_path

UI_READS = {
    "launch-hybrid-view-data-dialog",
    "view-data-dialog-show-aliases",
    "get-view-data-csvexport-settings-server",
    "get-view-data-dialog-tab-pres-model",
    "view-data-dialog-cleanup",
    "export-crosstab-server-dialog",
    "notify-on-export-crosstab-options-dialog-close",
    "notify-viz-viewer-toolbar-item-uiclosed",
}


def walk(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk(child)


def parse_models(document, max_fields):
    """Whitelisted metadata only; never copy dictionary values, SQL, cookies or handles."""
    result = []
    for obj in walk(document):
        if "genViewDataDialogPresModel" in obj:
            model = obj["genViewDataDialogPresModel"]
            provider = model.get("dataProviderPresModel", {})
            result.append(
                {
                    "kind": "view_data_inventory",
                    "source": provider.get("datasource", ""),
                    "worksheet": provider.get("visualIdPresModel", {}).get("worksheet", ""),
                    "dashboard": provider.get("visualIdPresModel", {}).get("dashboard", ""),
                    "tabs": [
                        {k: t.get(k) for k in ("viewDataTableId", "viewDataTableCaption", "isSummaryTable")}
                        for t in model.get("viewDataDialogTableIdWithCaptionList", [])[:max_fields]
                    ],
                    "export_supported": model.get("isExportSupported"),
                    "show_fields_supported": model.get("isShowFieldsSupported"),
                }
            )
        if "viewDataDialogTabPresModel" in obj:
            model = obj["viewDataDialogTabPresModel"]
            columns = model.get("underlyingDataTableColumns", [])
            by_id = {c.get("fn"): c for c in columns}
            fields = [
                {
                    "id": fn,
                    "name": by_id.get(fn, {}).get("fieldCaption", fn),
                    "type": by_id.get(fn, {}).get("dataType", "unknown"),
                }
                for fn in model.get("allColumns", [])[:max_fields]
            ]
            page = model.get("viewDataTablePagePresModel", {}).get("pageInfo", {})
            observed = {c.get("fn") for c in columns if c.get("isReferenced")}
            result.append(
                {
                    "kind": "view_data_fields",
                    "table": model.get("viewDataTableId", ""),
                    "fields": fields,
                    "observed_fields": [f for f in fields if f["id"] in observed],
                    "preview_rows": page.get("uRowCount", 0),
                    "preview_columns": page.get("uColumnCount", 0),
                    "total_rows": model.get("totalRowCount"),
                    "truncated": len(model.get("allColumns", [])) > max_fields,
                }
            )
    return result


def bound_preview(body):
    """maxRows=0 means unlimited in Tableau; always request exactly one preview row."""
    if not body:
        return body
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    if isinstance(data, dict) and any(k in data for k in ("topN", "maxRows")):
        return json.dumps({k: 1 if k in {"topN", "maxRows"} else v for k, v in data.items()})
    return re.sub(r'(name="(?:topN|maxRows)"\r?\n\r?\n)[^\r\n]+', lambda m: m.group(1) + "1", body)


class PreviewRoute:
    def __init__(self, route, body):
        self.route, self.body = route, body

    def __getattr__(self, name):
        return getattr(self.route, name)

    async def continue_(self, **kwargs):
        return await self.route.continue_(post_data=self.body, **kwargs)

    async def fetch(self, **kwargs):
        return await self.route.fetch(post_data=self.body, **kwargs)


class TableauDialogMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.dialog_models = []
        self.dialog_changed = asyncio.Event()
        self.dialog_limits = []
        self.preview_overrides = 0
        self.blocked_exports = 0

    def evidence(self):
        return super().evidence() | {
            "dialog_preview_overrides": self.preview_overrides,
            "dataset_export_requests_blocked": self.blocked_exports,
            "dialog_models_observed": len(self.dialog_models),
        }

    def permits_post(self, url):
        return super().permits_post(url) or (
            self.policy.discover_dialogs and urlsplit(url).path.rsplit("/", 1)[-1] in UI_READS
        )

    async def route(self, route):
        req = route.request
        command = urlsplit(req.url).path.rsplit("/", 1)[-1]
        if self.policy.discover_dialogs and (
            download_route(req.url) or command.startswith("export-") and command not in UI_READS
        ):
            self.blocked_exports += 1
            return await route.abort()
        if command == "get-view-data-dialog-tab-pres-model":
            body = bound_preview(req.post_data)
            if not body or not re.search(r'(?:name="(?:topN|maxRows)"|"(?:topN|maxRows)"\s*:)', body):
                self.dialog_limits.append("preview_limit_parameter_missing")
                return await route.abort()
            if body != req.post_data:
                self.preview_overrides += 1
                route = PreviewRoute(route, body)
        return await super().route(route)

    def finished(self, request):
        super().finished(request)
        command = urlsplit(request.url).path.rsplit("/", 1)[-1]
        if self.policy.discover_dialogs and command in UI_READS:
            task = asyncio.create_task(self.capture_dialog(request, command))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    async def capture_dialog(self, request, command):
        try:
            async with asyncio.timeout(self.timeout):
                response = await request.response()
                if response is None or response.status != 200:
                    return
                length = response.headers.get("content-length", "")
                if length.isdigit() and int(length) > self.policy.max_response_bytes:
                    self.dialog_limits.append("dialog_response_byte_limit")
                    return
                body = await response.body()
                if len(body) > self.policy.max_response_bytes:
                    self.dialog_limits.append("dialog_response_byte_limit")
                    return
                models = parse_models(json.loads(body), self.policy.max_fields)
                for model in models:
                    model.update(command=command, response_hash=hashlib.sha256(body).hexdigest())
                    self.dialog_models.append(model)
                if models:
                    self.dialog_changed.set()
        except Exception as exc:
            self.dialog_limits.append("dialog_metadata_unavailable:" + type(exc).__name__)

    async def inspect_dialogs(self, selected):
        paths = []
        await self.metadata("access_state")
        available = await self.page.evaluate(
            "typeof window.__magicTableau.viz.displayDialogAsync==='function'"
        )
        if not available:
            return paths
        for kind in ("ExportData", "ExportCrossTab")[: self.policy.max_dialogs]:
            start = len(self.dialog_models)
            self.dialog_changed.clear()
            before = set(self.context.pages)
            inventories = []
            try:
                async with asyncio.timeout(min(25, self.timeout)):
                    await self.page.evaluate(
                        "async kind=>{const s=window.__magicTableau;await s.viz.displayDialogAsync(s.api.TableauDialogType[kind])}",
                        kind,
                    )
                    if kind == "ExportData":
                        # A data viewer can be a popup or an inline frame. Wait for its field control.
                        async def find_viewer():
                            while True:
                                for page in self.context.pages:
                                    for frame in page.frames:
                                        if await frame.locator('[data-tb-test-id="show-fields-btn"]').count():
                                            return frame
                                await asyncio.sleep(0.05)

                        frame = await find_viewer()
                        tabs = frame.get_by_role("tab")
                        count = await tabs.count()
                        if count > self.policy.max_dialog_variants:
                            self.dialog_limits.append("dialog_tab_limit")
                        for index in range(max(1, min(count, self.policy.max_dialog_variants))):
                            if index:
                                self.dialog_changed.clear()
                                await tabs.nth(index).click()
                                await asyncio.wait_for(self.dialog_changed.wait(), min(10, self.timeout))
                            await frame.locator('[data-tb-test-id="show-fields-btn"]').click()
                            inventories.extend(
                                await frame.evaluate(DIALOG_INVENTORY, {"maxFields": self.policy.max_fields})
                            )
                            # Reveal unchecked fields through the viewer's own controls. Each
                            # resulting preview still passes through the one-row request guard.
                            choices = frame.locator(
                                '[data-tb-test-id="show-fields-list-id"] [role=option][aria-selected="false"]'
                            )
                            for _ in range(self.policy.max_dialog_variants):
                                if not await choices.count():
                                    break
                                self.dialog_changed.clear()
                                await choices.first.click()
                                await asyncio.wait_for(self.dialog_changed.wait(), min(10, self.timeout))
                                inventories.extend(
                                    await frame.evaluate(
                                        DIALOG_INVENTORY, {"maxFields": self.policy.max_fields}
                                    )
                                )
                            if await choices.count():
                                self.dialog_limits.append("dialog_field_choice_limit")
                            await frame.locator('[data-tb-test-id="show-fields-btn"]').click()
                        if not self.dialog_models[start:]:
                            await asyncio.wait_for(self.dialog_changed.wait(), min(10, self.timeout))
                    else:
                        for page in self.context.pages:
                            for frame in page.frames:
                                dialogs = frame.get_by_role("dialog")
                                if not await dialogs.count():
                                    continue
                                inventories.extend(
                                    await frame.evaluate(
                                        DIALOG_INVENTORY, {"maxFields": self.policy.max_fields}
                                    )
                                )
                                radios = dialogs.locator("input[type=radio]")
                                for index in range(
                                    min(await radios.count(), self.policy.max_dialog_variants)
                                ):
                                    await radios.nth(index).check()
                                    inventories.extend(
                                        await frame.evaluate(
                                            DIALOG_INVENTORY, {"maxFields": self.policy.max_fields}
                                        )
                                    )
                    await self.metadata("access_state")
                    dialog_selector = {**selected, "worksheet": ""}
                    for model in self.dialog_models[start:]:
                        if model["kind"] == "view_data_inventory":
                            dialog_selector["worksheet"] = model.get("worksheet", "")
                            dialog_selector["source"] = model.get("source", "")
                        fields = model.get("observed_fields", [])
                        observed = (
                            model.get("preview_rows") == 1
                            and model.get("preview_columns", 0) >= len(fields)
                            and bool(fields)
                        )
                        if model.get("preview_rows", 0) > 1:
                            self.dialog_limits.append("preview_row_bound_not_honored")
                        recipe = {
                            **dialog_selector,
                            "command": "access_dialog",
                            "arguments": {
                                "dialog": kind,
                                "fields": sorted(f["id"] for f in fields),
                            },
                            "table": model.get("table", ""),
                            "model": model["kind"],
                        }
                        paths.append(
                            make_path(
                                self.policy.url,
                                "tableau",
                                "SDK",
                                recipe,
                                fields or model.get("fields", []),
                                outcome="observed" if observed else "advertised",
                                parameter_state_confirmed=True,
                                scope="view_data_preview" if fields else "view_data_inventory",
                                **{k: v for k, v in model.items() if k not in {"fields", "observed_fields"}},
                            )
                        )
                    # Format/column controls are advertised capabilities, not completed exports.
                    for index, inv in enumerate(inventories):
                        paths.append(
                            make_path(
                                self.policy.url,
                                "tableau",
                                "SDK",
                                {
                                    **dialog_selector,
                                    "command": "access_dialog_controls",
                                    "arguments": {"dialog": kind},
                                    "variant": index,
                                },
                                [f for f in inv["fields"] if f["kind"] == "selectable_field"],
                                scope="dialog_options",
                                title=inv["title"],
                                formats=inv["formats"],
                                final_download_invoked=False,
                                field_count=inv["field_count"],
                            )
                        )
            except Exception as exc:
                self.dialog_limits.append("dialog_probe:" + kind + ":" + type(exc).__name__)
            finally:
                for page in list(self.context.pages):
                    if page not in before:
                        await page.close()
                    elif not page.is_closed():
                        for frame in page.frames:
                            close = frame.locator('[role=dialog] button[title="Close dialog"]')
                            if await close.count():
                                await close.first.click(timeout=2000)
        return paths
