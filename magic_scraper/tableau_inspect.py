"""Map published Tableau sheets, filters, parameters, and selectable data tables."""

import asyncio
import json
from pathlib import Path
from typing import Literal

from pydantic import Field

from .artifacts import atomic_write, write_bundle
from .discovery import Discovery
from .models import ApiOperation, DiscoveryRequest, utcnow
from .recipes import canonical
from .tableau_browser import TableauApiError, TableauBrowser
from .tableau_spec import TableauQuery, is_view
from .urls import clean, digest, safe_url


class TableauInspectRequest(DiscoveryRequest):
    browser: Literal["auto", "obscura", "chromium"] = "auto"
    max_requests: int = Field(default=1000, ge=1, le=5000)
    max_total_bytes: int = Field(default=100_000_000, ge=1024, le=200_000_000)
    max_response_bytes: int = Field(default=5_000_000, ge=1024, le=20_000_000)
    max_seconds: float = Field(default=180, ge=0.1, le=3600)
    max_sheets: int = Field(default=10, ge=1, le=100)
    max_domain_values: int = Field(default=2000, ge=1, le=100_000)
    timeout: float = Field(default=60, ge=0.1, le=120)


async def inspect_tableau(request: TableauInspectRequest, directory: Path):
    if not is_view(request.url):
        raise ValueError("Tableau inspection requires a published /views/WORKBOOK/VIEW URL")
    discovery = Discovery(request)
    browser = TableauBrowser(discovery, timeout=request.timeout, mode=request.browser)
    inventory, deferred, operations = {}, [], []
    try:
        async with asyncio.timeout(request.max_seconds):
            async with browser:
                inventory = await browser.call(
                    "inspect", maxSheets=request.max_sheets, maxValues=request.max_domain_values
                )
    except TableauApiError as exc:
        deferred.append({"reason": str(exc), "permission": exc.permission, "limit": exc.limit})
    except TimeoutError:
        deferred.append({"reason": "inspection_time_budget_exhausted"})
    finally:
        await discovery.transport.close()
    proof = discovery.graph.proof(
        request.url, "tableau_embedding_api_inventory", content_hash=digest(canonical(inventory))
    )
    root = discovery.graph.node(
        "page",
        request.url,
        label=inventory.get("workbook", "Tableau view"),
        evidence=proof,
        state="observed" if inventory else "candidate",
        platform="tableau",
    )

    def operation(selection, parent, columns=None):
        query = TableauQuery.model_validate(selection)
        identity = digest(canonical([request.url, query.model_dump()]))
        op = ApiOperation(
            id=identity,
            url=safe_url(request.url),
            effect="read",
            state="candidate",
            operation_name=query.mode
            + ":"
            + query.worksheet
            + (":" + query.logical_table_id if query.logical_table_id else ""),
            sources=[safe_url(request.url)],
            evidence_ids=[proof],
            request_shape={
                "tableau": query.model_dump(),
                **(
                    {"access_bindings": [discovery.transport.native.binding]}
                    if discovery.transport.native
                    else {}
                ),
            },
            response_fields=[c["name"] for c in columns or []],
            reason="SDK-declared collection interface; records not yet acquired",
        )
        operations.append(op.model_dump())
        node = discovery.graph.node(
            "api",
            request.url,
            key=identity,
            label=op.operation_name,
            evidence=proof,
            operation_id=identity,
            selection=query.model_dump(),
        )
        discovery.graph.link(parent, node, "exposes_tableau_reader", proof)

    if len(inventory.get("published", [])) > len(inventory.get("sheets", [])):
        deferred.append({"reason": "published_sheet_budget"})
    for sheet in inventory.get("sheets", []):
        sn = discovery.graph.node(
            "tableau_sheet", request.url, key=sheet["name"], label=sheet["name"], evidence=proof
        )
        discovery.graph.link(root, sn, "contains_published_sheet", proof)
        if sheet.get("activation", {}).get("error"):
            deferred.append(
                {"sheet": sheet["name"], "reason": "sheet_activation_failed", **sheet["activation"]["error"]}
            )
        if sheet.get("worksheetCount", 0) > len(sheet["worksheets"]):
            deferred.append({"sheet": sheet["name"], "reason": "worksheet_budget"})
        for ws in sheet["worksheets"]:
            wn = discovery.graph.node(
                "tableau_worksheet",
                request.url,
                key=sheet["name"] + ":" + ws["name"],
                label=ws["name"],
                evidence=proof,
            )
            discovery.graph.link(sn, wn, "contains_worksheet", proof)
            base = {"sheet": sheet["name"], "worksheet": ws["name"]}
            operation(base, wn, ws.get("columns", {}).get("value", []))
            for category in ("columns", "filters", "tables", "datasources"):
                if ws.get(category, {}).get("error"):
                    deferred.append(
                        {
                            "sheet": sheet["name"],
                            "worksheet": ws["name"],
                            "resource": category,
                            "reason": "sdk_metadata_unavailable",
                            **ws[category]["error"],
                        }
                    )
            for table in ws.get("tables", {}).get("value", []):
                operation({**base, "mode": "underlying", "logical_table_id": table["id"]}, wn)
            for ds in ws.get("datasources", {}).get("value", []):
                dn = discovery.graph.node(
                    "tableau_datasource", request.url, key=ds["id"], label=ds["name"], evidence=proof
                )
                discovery.graph.link(wn, dn, "uses_datasource", proof)
                if ds.get("tables", {}).get("error"):
                    deferred.append(
                        {
                            "datasource": ds["name"],
                            "reason": "logical_tables_unavailable",
                            **ds["tables"]["error"],
                        }
                    )
                for table in ds.get("tables", {}).get("value", []):
                    operation(
                        {
                            **base,
                            "mode": "datasource",
                            "datasource_id": ds["id"],
                            "logical_table_id": table["id"],
                        },
                        dn,
                    )
            for f in ws.get("filters", {}).get("value", []):
                fn = discovery.graph.node(
                    "tableau_filter",
                    request.url,
                    key=sheet["name"] + ":" + ws["name"] + ":" + f["field"],
                    label=f["field"],
                    evidence=proof,
                    filter_type=f["type"],
                    domain=f.get("domain"),
                )
                discovery.graph.link(wn, fn, "filtered_by", proof)
                domain = f.get("domain", {})
                if domain.get("error") or domain.get("value", {}).get("truncated"):
                    deferred.append(
                        {"worksheet": ws["name"], "field": f["field"], "reason": "filter_domain_partial"}
                    )
    for parameter in inventory.get("parameters", {}).get("value", []):
        pn = discovery.graph.node(
            "tableau_parameter",
            request.url,
            key=parameter["name"],
            label=parameter["name"],
            evidence=proof,
            data_type=parameter["type"],
            allowable_count=parameter["allowableCount"],
        )
        discovery.graph.link(root, pn, "uses_parameter", proof)
        if parameter["truncated"]:
            deferred.append({"parameter": parameter["name"], "reason": "parameter_domain_budget"})
    if inventory.get("parameters", {}).get("error"):
        deferred.append({"reason": "parameters_unavailable", **inventory["parameters"]["error"]})
    deferred.extend(browser.events)
    report = {
        "schema_version": 1,
        "url": safe_url(request.url),
        "at": utcnow(),
        "status": "partial" if deferred else "complete",
        "graph": discovery.graph.export(),
        "api_catalog": operations,
        "inventory": inventory,
        "coverage": {
            "meaning": "bounded SDK metadata inventory; no record completeness claim",
            "published_sheets": len(inventory.get("published", [])),
            "inspected_sheets": len(inventory.get("sheets", [])),
        },
        "deferred": deferred,
        "warnings": [],
        "metrics": discovery.transport.stats(),
        "browser": browser.evidence(),
    }
    artifacts = write_bundle(report, directory)
    path = directory / "tableau-inventory.json"
    atomic_write(path, json.dumps(clean(inventory), indent=2))
    artifacts["tableau-inventory.json"] = str(path.absolute())
    return {
        "status": report["status"],
        "operations": len(operations),
        "coverage": report["coverage"],
        "deferred": deferred,
        "artifacts": artifacts,
    }
