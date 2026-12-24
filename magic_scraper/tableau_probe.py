"""Verify a candidate session by reading the exact selected Tableau data interface."""

from .credentials import fingerprint
from .discovery import Discovery
from .tableau import columns_schema, records_from_page
from .tableau_browser import TableauBrowser
from .tableau_spec import TableauQuery


async def verify_tableau_probe(probe, request, delivery):
    profile = delivery.profile
    key = profile.operation_key(probe.url)
    if key not in profile.data.get("access_bindings", {}):
        profile.observe_headers(probe.url, {})
    policy = delivery.policy.model_copy(update={"url": probe.url})
    discovery = Discovery(policy, transport=delivery)
    browser = TableauBrowser(discovery, timeout=request.timeout, mode=request.browser, binding=key)
    try:
        async with browser:
            query = probe.tableau or TableauQuery()
            await browser.call("select", query=query.model_dump())
            metadata = await browser.call("open", pageSize=25)
            total, pages = metadata.get("total"), metadata.get("pages")
            if (
                type(total) is not int
                or type(pages) is not int
                or total < probe.min_records
                or (total == 0 and pages != 0)
                or (total > 0 and not 1 <= pages <= total)
                or metadata.get("mode") != query.mode
            ):
                raise ValueError("Tableau session probe reader contract failed")
            sample = None
            rows = []
            if pages:
                sample = await browser.call("page", page=0)
                columns_schema(sample.get("columns"))
                _, rows = records_from_page(sample, start=0, metadata=metadata)
                if not 1 <= len(rows) <= min(25, total):
                    raise ValueError("Tableau session probe page contract failed")
            if await browser.call("state") != metadata["state"]:
                raise ValueError("Tableau session probe selection changed")
        if browser.access_failure or browser.stop_reason:
            raise ValueError("Tableau session probe transport failed")
        return {
            "response_kind": "tableau",
            "access_binding": key,
            "source_rows": total,
            "reader_pages": pages,
            "sample_rows": len(rows),
            "selection_hash": fingerprint(query.model_dump()),
            "response_sha256": fingerprint([metadata, sample]),
            "engine": browser.runtime.selected,
        }
    finally:
        # Other probes still use ordinary exact-operation HTTP delivery.
        delivery.native = None
