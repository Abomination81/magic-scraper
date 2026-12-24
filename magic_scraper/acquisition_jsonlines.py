"""Manifest row-to-file edges and lineage for already scoped acquisition readers."""

from .batch_spec import digest
from .recipes import canonical
from .delimited_spec import named_delimited
from .spreadsheet_spec import named_spreadsheet
from .jsonl_spec import selected_jsonlines
from .jsondoc_spec import selected_jsondocument


def manifest_handoffs(a, job, artifacts):
    receipt = artifacts.get("member_links")
    if not receipt:
        return
    parent = a.store.read("job", job["parent"])
    for _, row in a.jsonl(receipt["path"]):
        key = digest(canonical([job["id"], row["source"], row["reference"]]))
        edge = dict(
            id=key,
            **{("jsondocuments_job" if job["kind"] == "jsondocuments" else "jsonlines_job"): job["id"]},
            artifact=receipt,
            source_node="file:" + row["source"]["file"],
            **row,
        )
        if row["status"] == "resolved":
            target = row["target"]
            edge["target_node"] = "file:" + target["sha"]
            if parent["kind"] != "archive":
                raise ValueError("Manifest member reference has no archive parent")
            name = target["name"].lower()
            kind = (
                "pdf"
                if name.endswith(".pdf") and a.request.extract_pdf
                else "parquet"
                if name.endswith(".parquet") and a.request.extract_parquet
                else "delimited"
                if named_delimited(name) and a.request.delimited is not None
                else "spreadsheet"
                if named_spreadsheet(name) and a.request.spreadsheet is not None
                else "jsonlines"
                if selected_jsonlines(name, "", a.request.jsonlines)
                else "jsondocuments"
                if selected_jsondocument(name, "", a.request.jsondocuments)
                else ""
            )
            if kind:
                # Reuse the same format/source job and its selection. A reference
                # does not broaden an include policy or create one reader per row.
                spec = dict(source=parent["id"], archive_source=True, format=kind)
                child = a.store.read("job", digest(canonical([kind, spec])))
                if child:
                    edge["reader_job"] = a.enqueue(
                        kind,
                        spec,
                        dict(manifest_edge=key, manifest_job=job["id"], target=target),
                        parent["id"],
                    )
        a.store.put("file_link", key, edge)
