"""Plan follow-up jobs from frontier tasks, downloaded files and child results."""

from pathlib import Path

from ..acquisition_arcgis import enqueue_associated, enqueue_graph_attachments
from ..acquisition_archives import archive_handoffs
from ..acquisition_captures import browser_handoffs
from ..acquisition_hub import enqueue_hub
from ..acquisition_jsonlines import manifest_handoffs
from ..acquisition_tableau import enqueue_tableau, inventory_handoffs
from ..archive_spec import named_archive
from ..batch_spec import digest
from ..delimited_spec import named_delimited
from ..export_spec import ExportRecipe
from ..file_batch import FileItem
from ..file_source import source_name
from ..gzip_spec import selected_gzip
from ..jsondoc_spec import selected_jsondocument
from ..jsonl_spec import selected_jsonlines
from ..models import ApiOperation
from ..recipes import canonical, compile_operation, initial_plan
from ..spreadsheet_spec import named_spreadsheet
from ..tar_spec import selected_tar
from ..urls import safe_url


def plan_discovery_task(workflow, task):
    if enqueue_hub(workflow, task) or enqueue_tableau(workflow, task):
        return
    if task["status"] == "export" and task.get("export_hint"):
        hint = task["export_hint"]
        key = workflow.enqueue(
            "export",
            ExportRecipe(url=hint["url"], adapter=hint.get("adapter", "json_job")).model_dump(),
            {"resource": task["id"], "trigger": "observed_http_202"},
            "discovery",
        )
        job = workflow.store.read("job", key)
        if job["status"] == "pending":
            job["not_before"] = max(job.get("not_before", 0), hint["not_before"])
            workflow.store.put("job", key, job)
        return
    if task["status"] == "download":
        if workflow.request.download_files:
            item = FileItem(url=task["item"]["url"])
            workflow.enqueue("file", item.model_dump(), {"resource": task["id"]}, "discovery")
        return
    if task["status"] != "done" or not workflow.request.collect_apis:
        return
    for raw in (task.get("report") or {}).get("api_catalog", []):
        if (
            raw["url"] != safe_url(task["item"]["url"])
            or raw["method"] != "GET"
            or raw["response_kind"] != "records"
            or raw["unresolved"]
            or raw["effect"] == "write"
        ):
            continue
        source = {"resource": task["id"], "operation": raw["id"]}
        try:
            op = ApiOperation.model_validate({**raw, "url": task["item"]["url"]})
            recipe = compile_operation(op)
            plan = initial_plan(recipe)
            # Keep filter values, collapse only the paging position recognized by the compiler.
            recipe = recipe.model_copy(update={"url": plan["url"], "source_operation_id": ""})
        except ValueError:
            workflow.issue(
                digest(canonical(source)),
                "automatic_api_recipe_requires_review",
                source,
            )
            continue
        workflow.enqueue("api", recipe.model_dump(), source, "discovery")


def _source_metadata(row):
    item = row["item"]
    return source_name(item), item.get("content_type") or row["result"].get("content_type", "")


def extraction_format(request, row, payload, *, repository):
    with Path(payload["path"]).open("rb") as stream:
        magic = stream.read(1024)
    kind = "pdf" if b"%PDF-" in magic else "parquet" if magic.startswith(b"PAR1") else ""
    if request.archive is not None:
        if selected_tar(request.archive.tar, *_source_metadata(row), magic):
            kind = "archive"
        if selected_gzip(request.archive.gzip, *_source_metadata(row), magic):
            kind = "archive"
    if kind == "archive":
        return kind, True
    if kind == "pdf":
        return kind, request.extract_pdf
    if kind == "parquet":
        return kind, request.extract_parquet
    if request.delimited is not None:
        # Repository queues select delimited files only by the declared name and type.
        if repository:
            item = row["item"]
            metadata = item["name"], item.get("content_type", "")
        else:
            metadata = _source_metadata(row)
        if named_delimited(*metadata):
            return "delimited", True
    if selected_jsonlines(*_source_metadata(row), request.jsonlines):
        return "jsonlines", True
    if request.spreadsheet is not None and named_spreadsheet(*_source_metadata(row)):
        return "spreadsheet", True
    if request.archive is not None and named_archive(
        *_source_metadata(row), request.archive.gzip, request.archive.tar
    ):
        return "archive", True
    if selected_jsondocument(*_source_metadata(row), request.jsondocuments):
        return "jsondocuments", True
    return "", False


def plan_handoffs(workflow, kind, job, result, artifacts):
    if kind == "discovery":
        workflow.discovery_handoffs()
    elif kind == "browser":
        browser_handoffs(workflow, job, artifacts)
    elif kind == "tableau":
        inventory_handoffs(workflow, job, result, artifacts)
    elif kind == "file":
        if result.get("accepted"):
            workflow.file_handoffs(job, artifacts)
    elif kind in {"hub", "attachments"} and result.get("accepted"):
        workflow.hub_handoffs(job, artifacts)
    elif kind == "archive" and result.get("accepted"):
        archive_handoffs(workflow, job, artifacts)
    elif kind == "export" and result.get("manifest_ready"):
        for ordinal, item in workflow.jsonl(artifacts["manifest"]["path"]):
            parsed = FileItem.model_validate(item)
            provenance = parsed.provenance
            parsed.provenance = {}
            workflow.enqueue(
                "file",
                parsed.model_dump(),
                {"export": job["id"], "ordinal": ordinal, "source": provenance},
                job["id"],
            )
    elif kind == "jsonlines" or (kind == "jsondocuments" and result.get("accepted")):
        manifest_handoffs(workflow, job, artifacts)
        workflow.record_handoffs(job, artifacts)
    elif kind in {"api", "parquet", "pdf", "delimited", "spreadsheet", "related"}:
        workflow.record_handoffs(job, artifacts)
        if kind == "api":
            enqueue_associated(workflow, job, result)
        elif kind == "related":
            enqueue_graph_attachments(workflow, job, result)
