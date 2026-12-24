"""Dedicated v3 tools; inherited v2 MCP remains available separately."""

from contextlib import asynccontextmanager, redirect_stdout
from pathlib import Path
import logging
import sys
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from . import __version__
from .models import ApiOperation, DiscoveryRequest, RecoveryRequest
from .public_catalog import CatalogRequest, read_catalog
from .service import execute
from .downloads import DownloadRequest, download
from .harvest import HarvestRequest, harvest
from .recipes import compile_operation
from .explore import ExploreRequest
from .sessions import PrepareSessionRequest, ProfileLease, prepare_session
from .tableau_inspect import TableauInspectRequest, inspect_tableau
from .artifacts import atomic_write
from .batch import harvest_batch
from .batch_spec import BatchOptions, BatchRequest, TableauBatchRequest, compile_tableau_batch, read_json
from .tableau_walk import TableauWalkRequest, walk_tableau
from .reconcile import ReconcileRequest, reconcile
from .adaptive import AdaptiveRequest, harvest_adaptive
from .file_batch import FileBatchOptions, download_batch, plan_downloads
from .attachments import AttachmentRequest, harvest_attachments
from .hub import HubRequest, harvest_hub
from .parquet import ParquetRequest, extract_parquet
from .delimited import DelimitedRequest, extract_delimited
from .spreadsheet import SpreadsheetRequest, extract_spreadsheets
from .archives import ArchiveRequest, extract_archives
from .jsonl import JSONLinesRequest, extract_jsonlines
from .jsondoc import JSONDocumentRequest, extract_jsondocuments
from .pdf_spec import PDFRequest
from .documents import extract_documents
from .related import RelatedRequest, harvest_related
from .frontier import crawl_resources
from .frontier_spec import FrontierRequest
from .acquisition import acquire_site
from .acquisition_spec import AcquisitionRequest
from .export_spec import ExportRequest
from .exports import harvest_export
from .captures import CaptureCompileRequest, compile_capture

from .access_spec import AccessDiscoveryRequest
from .access_paths import discover_access
from .captcha_tool import CaptchaRequest, solve_captcha


@asynccontextmanager
async def server_lifespan(_server):
    # The SDK has already opened the protocol stream. Keep incidental output
    # from lazy imports and concurrent tools away from the JSON-RPC pipe.
    with redirect_stdout(sys.stderr):
        yield {}


class ValidatedMCP(FastMCP):
    """Reject misspelled top-level options before FastMCP can discard them."""

    async def call_tool(self, name, arguments):
        tool = self._tool_manager.get_tool(name)
        if tool is not None and arguments:
            unknown = arguments.keys() - tool.parameters.get("properties", {}).keys()
            if unknown:
                raise ToolError(f"Unknown argument for {name}: {', '.join(sorted(unknown))}")
        return await super().call_tool(name, arguments)


mcp = ValidatedMCP("magic-scraper-v3", lifespan=server_lifespan)


@mcp.tool()
async def discover_access_paths(request: AccessDiscoveryRequest, output_dir: str) -> dict:
    """Discover field schemas and read paths automatically; compare them in fresh browser contexts without exporting records."""
    return await discover_access(request, output_dir)


@mcp.tool()
async def solve_captcha_tool(request: CaptchaRequest) -> dict:
    """Render one URL and solve its captcha with 2Captcha. If that fails, a visible browser window opens for a person to solve it."""
    return await solve_captcha(request)


@mcp.tool()
def compile_captured_api(request: CaptureCompileRequest) -> dict:
    """Compile one sealed concrete POST/GraphQL capture, preserving its exact filters and private request reference."""
    return compile_capture(request).model_dump()


@mcp.tool()
async def harvest_export_job(request: ExportRequest, output_dir: str) -> dict:
    """Resume an asynchronous read-export job or Hugging Face conversion manifest, retain partial-result status and acquire original files."""
    return await harvest_export(request, output_dir)


@mcp.tool()
async def acquire_discovered_resources(request: AcquisitionRequest, output_dir: str) -> dict:
    """Resume discovery, browser jobs and verified native inventories; collect observed APIs, Tableau readers and exports, extract files and feed links back into the site graph."""
    return await acquire_site(request, output_dir)


@mcp.tool()
async def discover_resource_frontier(request: FrontierRequest, output_dir: str) -> dict:
    """Resume linked URLs, PDF/related-record imports and API discovery; preserve provenance and recover verified moved resources."""
    return await crawl_resources(request, output_dir)


@mcp.tool()
async def harvest_arcgis_relationships(request: RelatedRequest, output_dir: str) -> dict:
    """Resume declared related records as a graph, retain every edge, and verify memberships, records and metadata."""
    return await harvest_related(request, output_dir)


@mcp.tool()
def extract_pdf_documents(request: PDFRequest, output_dir: str) -> dict:
    """Resume acquired PDF pages and embedded files with OCR, table/cell geometry, forms, links and binary evidence."""
    return extract_documents(request, output_dir)


@mcp.tool()
def extract_json_files(request: JSONDocumentRequest, output_dir: str) -> dict:
    """Resume exact JSON documents or declared arrays, with complete source framing and member lineage."""
    return extract_jsondocuments(request, output_dir)


@mcp.tool()
def extract_jsonlines_files(request: JSONLinesRequest, output_dir: str) -> dict:
    """Resume acquired JSONL/NDJSON records with exact numbers, original lines and observed manifest-to-file links."""
    return extract_jsonlines(request, output_dir)


@mcp.tool()
def extract_archive_files(request: ArchiveRequest, output_dir: str) -> dict:
    """Resume verified ZIP and opt-in gzip/TAR files with original container lineage and atomic payloads."""
    return extract_archives(request, output_dir)


@mcp.tool()
def extract_spreadsheet_files(request: SpreadsheetRequest, output_dir: str) -> dict:
    """Resume sparse OOXML cells, strings, formulas, styles and package inventory from verified acquired files."""
    return extract_spreadsheets(request, output_dir)


@mcp.tool()
def extract_delimited_files(request: DelimitedRequest, output_dir: str) -> dict:
    """Resume faithful CSV/TSV positional records from verified acquired files, preserving strings and duplicate headings."""
    return extract_delimited(request, output_dir)


@mcp.tool()
def extract_parquet_files(request: ParquetRequest, output_dir: str) -> dict:
    """Resume all Parquet rows/columns from a completed file queue, preserving source positions and embedded binaries."""
    return extract_parquet(request, output_dir)


@mcp.tool()
async def harvest_hub_repository(request: HubRequest, output_dir: str) -> dict:
    """Pin a Hugging Face repository commit, resume its paginated file inventory/downloads and verify source checksums."""
    return await harvest_hub(request, output_dir)


@mcp.tool()
def plan_file_downloads(discovery_report: str, output_file: str) -> dict:
    """Compile concrete download nodes into a private JSONL manifest with source evidence."""
    return plan_downloads(discovery_report, output_file)


@mcp.tool()
async def download_file_batch(manifest_file: str, output_dir: str, options: FileBatchOptions) -> dict:
    """Resume file transfers with SHA-256 verification, shared budgets and every manifest association retained."""
    return await download_batch(manifest_file, output_dir, options)


@mcp.tool()
async def harvest_arcgis_attachments(request: AttachmentRequest, output_dir: str) -> dict:
    """Discover attachments for collected ArcGIS feature IDs, download originals and recheck their inventories."""
    return await harvest_attachments(request, output_dir)


@mcp.tool()
async def harvest_tableau_adaptive(request: AdaptiveRequest, output_dir: str) -> dict:
    """Choose bounded categorical partitions from live counts/domains, verify contexts, resume collection and optionally reconcile a reference."""
    return await harvest_adaptive(request, Path(output_dir))


@mcp.tool()
def reconcile_datasets(request: ReconcileRequest, output_dir: str) -> dict:
    """Resume exact occurrence/identity comparison of dataset artifacts, with input hashes and complete difference files."""
    return reconcile(request, Path(output_dir))


@mcp.tool()
async def discover_tableau_paths(request: TableauWalkRequest, output_dir: str) -> dict:
    """Discover conditional native choices, replay prefixes, verify the saved tree and emit collection manifests."""
    return await walk_tableau(request, Path(output_dir))


@mcp.tool()
def plan_tableau_collections(request: TableauBatchRequest, output_file: str) -> dict:
    """Compile inspected native filter/parameter choices into a bounded, private collection manifest."""
    manifest = compile_tableau_batch(request)
    path = Path(output_file).expanduser().absolute()
    atomic_write(path, manifest.model_dump_json(indent=2))
    return {
        "status": "planned",
        "partitions": len(manifest.partitions),
        "manifest_file": str(path),
        "coverage": "selected_observed_choices",
    }


@mcp.tool()
async def harvest_collection_batch(manifest_file: str, output_dir: str, options: BatchOptions) -> dict:
    """Resume collection partitions, preserve all rows, and measure content/identity overlap with durable evidence."""
    manifest, _ = read_json(manifest_file)
    return await harvest_batch(BatchRequest(manifest=manifest, **options.model_dump()), Path(output_dir))


@mcp.tool()
async def discover_site(request: DiscoveryRequest, output_dir: str = "") -> dict:
    """Map a scoped website and identify APIs. Returns counts and complete artifact paths."""
    result, _ = await execute(request, output=Path(output_dir) if output_dir else None)
    return result


@mcp.tool()
async def discover_apis(request: DiscoveryRequest, output_dir: str = "") -> dict:
    """Discover static, declared, and optionally browser-observed APIs; verify safe GET candidates."""
    result, report = await execute(request, output=Path(output_dir) if output_dir else None)
    result["preview"] = report["api_catalog"][:20]
    result["preview_is_complete"] = len(report["api_catalog"]) <= 20
    return result


@mcp.tool()
async def resolve_resource(request: RecoveryRequest, output_dir: str = "") -> dict:
    """Recover a moved resource using publisher links, stable IDs, and populated required fields."""
    result, report = await execute(request, output=Path(output_dir) if output_dir else None)
    result["candidates"] = report["candidates"]
    return result


@mcp.tool()
async def download_resource(request: DownloadRequest, output_file: str) -> dict:
    """Stream a file to disk, resume verified checkpoints, and return an integrity receipt."""
    return await download(request, Path(output_file))


@mcp.tool()
async def compile_api_recipe(
    operation: ApiOperation, allow_read_post: bool = False, requests_dir: str = ""
) -> dict:
    """Compile GET, supported GraphQL/SODA3 queries, or explicitly read-only JSON POST into a recipe."""
    return compile_operation(
        operation, allow_read_post=allow_read_post, requests_dir=requests_dir or None
    ).model_dump()


@mcp.tool()
async def harvest_api(request: HarvestRequest, output_dir: str) -> dict:
    """Collect a JSON API into a durable job; optionally verify and repair a declared session before resuming."""
    return await harvest(request, Path(output_dir))


@mcp.tool()
async def explore_site(request: ExploreRequest, output_dir: str = "") -> dict:
    """Explore bounded browser states, reveal controls/routes/APIs, and optionally retain SSE/WebSocket messages with action-linked evidence."""
    result, _ = await execute(request, output=Path(output_dir) if output_dir else None)
    return result


@mcp.tool()
async def read_public_catalog(request: CatalogRequest) -> dict:
    """Read public metadata without a browser. For internet_archive supply subject to group editions by Open Library work ID. For crossref supply issn, year and volume to select exact journal volumes across adjacent years. Optional page and max_pages. Each result names its independent source and raw run. Does not retrieve protected pages."""
    return await read_catalog(request)


@mcp.tool()
def audit_saved_records(
    run_ids: list[str], keys: list[str], expected_total: int | None = None, compare: bool = False
) -> dict:
    """Audit saved records offline by stable ID fields or JSON Pointers. Default union keeps the first row and reports duplicates, changes and offsets. Set compare=true with [reference, candidate] for the same filters and date to check pagination even when counts match. expected_total checks distinct IDs per run in comparison mode. Use read_result for missing_ids (reference only), extra_ids (candidate only), duplicates and missing_keys. Locations use one-based saved pages and zero-based row offsets. Only observed IDs are compared. Scope and site completeness are unverified."""
    from .page_audit import audit

    return audit(run_ids, keys, expected_total, compare=compare)


@mcp.tool()
def extract_saved_html(html_file: str, source_url: str) -> dict:
    """Extract a manually saved, authorized UTF-8 HTML page offline, including registry results, details and links. Supply an absolute .html file path and original HTTP(S) URL. Does not execute scripts, submit forms or fetch links."""
    from .page_forms import saved_page

    return saved_page(html_file, source_url)


@mcp.tool()
async def inspect_tableau_view(request: TableauInspectRequest, output_dir: str) -> dict:
    """Map published Tableau worksheets, data tables, filter domains and parameters into collection recipes."""
    return await inspect_tableau(request, Path(output_dir))


@mcp.tool()
async def prepare_access_profile(request: PrepareSessionRequest) -> dict:
    """Prepare a scoped browser profile for login or human verification. Set headed=true and provide a ready_selector visible only after verification. Optional HTTP read probes verify access. Returns metadata only."""
    return await prepare_session(request)


@mcp.tool()
def inspect_access_profile(profile: str, profiles_dir: str = "") -> dict:
    """Inspect only profile origin grants, expiry, counts and access state, never stored credentials."""
    lease = ProfileLease(profile, profiles_dir or None, allow_expired=True)
    try:
        return lease.metadata()
    finally:
        lease.close()


def parse_mcp_args(argv: list[str] | None = None):
    import argparse

    parser = argparse.ArgumentParser(
        prog="magic-scraper-mcp",
        description="Start the Magic Scraper MCP server over standard input and output.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--compact", action="store_true", help="Expose the 7-tool compact MCP surface (default)."
    )
    mode.add_argument("--full", action="store_true", help="Expose all specialist MCP tools directly.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None):
    args = parse_mcp_args(argv)
    if not args.full:
        from .keychain import main as compact_main

        return compact_main()

    # HTTP client INFO logs include full URLs, which can contain signed credentials.
    for logger in ("httpx", "httpcore"):
        logging.getLogger(logger).setLevel(logging.WARNING)
    mcp.run()


if __name__ == "__main__":
    main()
