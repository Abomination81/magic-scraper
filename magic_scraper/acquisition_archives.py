"""Completed archive-member handoffs with explicit nesting scope and lineage."""

from pathlib import Path
from .archive_spec import named_archive
from .gzip_spec import selected_gzip
from .tar_spec import selected_tar
from .delimited_spec import named_delimited
from .spreadsheet_spec import named_spreadsheet
from .jsonl_spec import selected_jsonlines
from .jsondoc_spec import selected_jsondocument
from .batch_spec import digest
from .recipes import canonical


def archive_handoffs(a, job, artifacts):
    a.snapshots.pin(a.job_directory(job) / "archive-files.json")
    for _, row in a.jsonl(artifacts["associations"]["path"]):
        payload = a.snapshots.pin(row["file"])
        if (payload["sha256"], payload["bytes"]) != (row["result"]["sha256"], row["result"]["bytes"]):
            raise ValueError("Archive member payload disagrees with its receipt")
        reference = dict(
            archive_job=job["id"],
            member=row["item"]["provenance"],
            name=row["item"]["name"],
            payload=payload,
            member_inventory=artifacts["members"],
            parent_sources=artifacts["sources"],
            parent_associations=artifacts["source_associations"],
        )
        key = digest(canonical([job["id"], row["item"]["provenance"]["member"]]))
        a.store.put("native_file", key, reference)
        with Path(payload["path"]).open("rb") as stream:
            magic = stream.read(1024)
        name = row["item"]["name"]
        kind = "pdf" if b"%PDF-" in magic else "parquet" if magic.startswith(b"PAR1") else ""
        depth = job["spec"].get("archive_depth", 1)
        if selected_gzip(a.request.archive.gzip, name, "", magic) or selected_tar(
            a.request.archive.tar, name, "", magic
        ):
            if depth >= a.request.archive.nested_depth:
                a.issue(key, "archive_nesting_boundary_original_member_preserved", reference)
                continue
            kind = "archive"
        if not kind and a.request.delimited is not None and named_delimited(name):
            kind = "delimited"
        if not kind and a.request.spreadsheet is not None and named_spreadsheet(name):
            kind = "spreadsheet"
        if not kind and selected_jsonlines(name, "", a.request.jsonlines):
            kind = "jsonlines"
        if not kind and named_archive(name, gzip=a.request.archive.gzip, tar=a.request.archive.tar):
            if depth >= a.request.archive.nested_depth:
                a.issue(key, "archive_nesting_boundary_original_member_preserved", reference)
                continue
            kind = "archive"
        if not kind and selected_jsondocument(name, "", a.request.jsondocuments):
            kind = "jsondocuments"
        enabled = (
            kind in {"delimited", "spreadsheet", "archive", "jsonlines", "jsondocuments"}
            or kind == "pdf"
            and a.request.extract_pdf
            or kind == "parquet"
            and a.request.extract_parquet
        )
        if enabled:
            spec = dict(source=job["id"], archive_source=True, format=kind)
            if kind == "archive":
                spec["archive_depth"] = depth + 1
            a.enqueue(kind, spec, reference, job["id"])
        else:
            a.issue(key, "archive_member_preserved_without_automatic_extraction", reference)
