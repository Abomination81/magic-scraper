"""Stream new discovery resources from document links and structured records."""

from ..acquisition_store import AcquisitionLimit
from ..batch_spec import digest
from ..frontier_spec import ResourceItem, url_values
from ..jsonl_reader import url_values as jsonl_urls
from ..recipes import canonical


def _document_links(workflow, job, row):
    uri = row.get("link", {}).get("uri", "")
    if not isinstance(uri, str) or not uri:
        return []
    if ":" in uri.split("/", 1)[0] and not uri.startswith(("http://", "https://")):
        return []
    from ..urls import normalize_url

    if uri.startswith(("http://", "https://")):
        return [(normalize_url(uri), "/link/uri")]
    parent = workflow.store.read("job", job["parent"])
    if parent["kind"] in {"archive", "browser"}:
        workflow.issue(
            digest(canonical([job["id"], row.get("file"), row.get("page"), row.get("index")])),
            "relative_document_link_base_unresolved",
            {
                "job": job["id"],
                "file": row.get("file"),
                "page": row.get("page"),
                "uri": uri,
            },
        )
        return []
    if parent["kind"] in {"hub", "attachments"}:
        reference = workflow.store.read("native_file", digest(canonical([parent["id"], row["file"]])))
        if not reference:
            raise ValueError("Extracted PDF link has no acquired repository file")
        base = reference["url"]
    else:
        base = parent["spec"]["url"]
    return [(normalize_url(uri, base), "/link/uri")]


def _record_links(kind, row):
    if kind in {"jsonlines", "jsondocuments"}:
        return jsonl_urls(row["record"])
    if kind == "spreadsheet":
        # Only cell values can be links, not XML namespace or style metadata.
        return url_values({"value": row.get("record", {}).get("value")})
    if kind in {"parquet", "delimited", "related"}:
        return url_values(row.get("record", row))
    return url_values(row)


def delivery_items(workflow, job, receipt):
    kind = job["kind"]
    count = 0
    for ordinal, row in workflow.jsonl(receipt["path"]):
        if kind == "pdf":
            urls = _document_links(workflow, job, row)
            position = [row.get("file"), row.get("page"), row.get("index")]
        else:
            urls = _record_links(kind, row)
            position = ordinal
        for url, pointer in urls:
            key = digest(canonical([job["id"], position, pointer]))
            row_hash = digest(canonical(row))
            old = workflow.store.read("delivery", key)
            if old:
                if old["row_hash"] != row_hash:
                    raise ValueError("An already delivered record/link changed")
                continue
            source = {
                "job": job["id"],
                "position": position,
                "pointer": pointer,
                "row_hash": row_hash,
                "artifact_sha256": receipt["sha256"],
            }
            try:
                item = ResourceItem(url=url, provenance=source)
            except ValueError:
                workflow.issue(key, "non_replayable_record_link", source)
                continue
            count += 1
            if count > workflow.request.max_links_per_stage:
                raise AcquisitionLimit("stage_link_limit")
            workflow.store.put("delivery", key, {"id": key, **source})
            yield item.model_dump()
