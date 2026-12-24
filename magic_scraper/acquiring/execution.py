"""Run child engines without committing parent workflow state."""

from ..acquisition_arcgis import associated_request
from ..acquisition_captures import browser_request
from ..acquisition_hub import hub_request
from ..acquisition_tableau import inventory_request
from ..archive_spec import ArchiveRequest
from ..archives import extract_archives
from ..artifacts import atomic_write
from ..attachments import harvest_attachments
from ..delimited import DelimitedRequest, extract_delimited
from ..documents import extract_documents
from ..explore import explore
from ..export_spec import ExportRecipe, ExportRequest
from ..exports import harvest_export
from ..file_batch import download_batch
from ..frontier import crawl_resources
from ..frontier_spec import ResourceImport
from ..harvest import HarvestRequest, harvest
from ..hub import harvest_hub
from ..jsondoc import JSONDocumentRequest, extract_jsondocuments
from ..jsonl import JSONLinesRequest, extract_jsonlines
from ..parquet import ParquetRequest, extract_parquet
from ..pdf_spec import PDFRequest
from ..recipes import CollectionRecipe, canonical
from ..related import harvest_related
from ..spreadsheet import SpreadsheetRequest, extract_spreadsheets
from ..tableau_inventory import inventory_tableau


async def run_job(workflow, job, directory, pending):
    kind = job["kind"]
    if kind == "discovery":
        values = workflow.options(workflow.request.discovery)
        # Discovery's own URL/seed set defines scope; preserve its existing contract.
        values["allowed_hosts"] = workflow.request.discovery.allowed_hosts
        if workflow.request.hub is not None and workflow.request.download_files:
            values["hub_origins"] = workflow.request.hub.origins
        if workflow.request.tableau is not None and workflow.request.collect_apis:
            values["tableau_origins"] = workflow.request.tableau.origins
        values["imports"] = [ResourceImport.model_validate(h["spec"]) for h in pending]
        return await crawl_resources(
            type(workflow.request.discovery).model_validate(values),
            directory,
            client=workflow.client,
            initial_access=workflow.access.states,
        )
    if kind == "api":
        values = workflow.options(workflow.request.harvest)
        if job["spec"].get("request_ref"):
            values["requests_dir"] = str(workflow.directory / "requests")
        values["recipe"] = CollectionRecipe.model_validate(job["spec"])
        values["session_repair"] = workflow.api_repair(values["recipe"], values.get("requests_dir"))
        return await harvest(
            HarvestRequest.model_validate(values),
            directory,
            client=workflow.client,
            initial_access=workflow.access.states,
        )
    if kind == "browser":
        result, _ = await explore(
            browser_request(workflow, job), directory, initial_access=workflow.access.states
        )
        return result
    if kind == "file":
        manifest = workflow.directory / "manifests" / (job["id"] + ".jsonl")
        workflow.snapshots.check_path(manifest)
        manifest.parent.mkdir(mode=0o700, exist_ok=True)
        raw = canonical(job["spec"]) + "\n"
        if manifest.exists() and manifest.read_text() != raw:
            raise ValueError("Immutable file manifest changed")
        if not manifest.exists():
            atomic_write(manifest, raw)
        options = type(workflow.request.downloads).model_validate(
            workflow.options(workflow.request.downloads)
        )
        return await download_batch(
            manifest, directory, options, client=workflow.client, initial_access=workflow.access.states
        )
    if kind == "export":
        values = workflow.options(workflow.request.export_options)
        values.update(
            recipe=ExportRecipe.model_validate(job["spec"]),
            download_files=False,
            initial_retry_at=job.get("not_before", 0),
        )
        return await harvest_export(
            ExportRequest.model_validate(values),
            directory,
            client=workflow.client,
            initial_access=workflow.access.states,
        )
    if kind == "hub":
        return await harvest_hub(
            hub_request(workflow, job),
            directory,
            client=workflow.client,
            initial_access=workflow.access.states,
        )
    if kind == "tableau":
        return await inventory_tableau(
            inventory_request(workflow, job),
            directory,
            client=workflow.client,
            initial_access=workflow.access.states,
        )
    if kind in {"attachments", "related"}:
        function = harvest_attachments if kind == "attachments" else harvest_related
        return await function(
            associated_request(workflow, job),
            directory,
            client=workflow.client,
            initial_access=workflow.access.states,
        )
    if kind in {"pdf", "parquet", "delimited", "spreadsheet", "archive", "jsonlines", "jsondocuments"}:
        return _extract(workflow, job, directory)
    raise ValueError("Unsupported acquisition job kind: " + kind)


def _extract(workflow, job, directory):
    kind = job["kind"]
    source = workflow.job_directory(workflow.store.read("job", job["parent"]))
    if job["spec"].get("browser_file_source"):
        source = workflow.snapshots.check_path(workflow.directory / job["spec"]["browser_file_source"])
    elif job["spec"].get("queue") == "downloads":
        source /= "downloads"
    options = workflow.request.documents if kind == "pdf" else getattr(workflow.request, kind)
    if options is None:
        raise ValueError("Requested file extraction policy is not enabled")
    values = workflow.options(options)
    values["source_dir"] = str(source)
    if kind == "delimited" and job["spec"].get("delimited_url_names"):
        values["url_names"] = True
    values.pop("nested_depth", None)
    if kind in {"jsondocuments", "jsonlines"}:
        values["max_record_bytes"] = min(values["max_record_bytes"], workflow.request.max_line_bytes)
    if kind == "jsondocuments":
        return extract_jsondocuments(JSONDocumentRequest.model_validate(values), directory)
    if kind == "jsonlines":
        return extract_jsonlines(JSONLinesRequest.model_validate(values), directory)
    if kind == "archive":
        return extract_archives(ArchiveRequest.model_validate(values), directory)
    if kind == "pdf":
        return extract_documents(PDFRequest.model_validate(values), directory)
    if kind == "parquet":
        return extract_parquet(ParquetRequest.model_validate(values), directory)
    if kind == "delimited":
        return extract_delimited(DelimitedRequest.model_validate(values), directory)
    return extract_spreadsheets(SpreadsheetRequest.model_validate(values), directory)
