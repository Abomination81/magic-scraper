# Bulk files and ArcGIS attachments

V3 a14 connects discovered download links and collected ArcGIS records to durable file acquisition. Transfers reuse the existing streaming downloader, profile grants, redirect checks, robots policy, validators, checksums, and resumable byte checkpoints. No extra package is required.

## Discovered links to downloaded files

```sh
.venv/bin/magic-scraper discover https://example.com/catalog --out runs/catalog
.venv/bin/magic-scraper plan-downloads runs/catalog/report.json --out runs/files.jsonl
.venv/bin/magic-scraper download-batch runs/files.jsonl --out runs/downloads
```

Use the actual saved discovery report path. `plan-downloads` selects concrete graph nodes whose kind is `download`; it carries node IDs, discovery report SHA-256, and evidence IDs into each manifest entry. Invalid/redacted credential URLs go into a complete `.skipped.jsonl` artifact, with only a bounded preview returned by MCP. A sanitized signed URL cannot be reconstructed. An original private manifest or a profile-authenticated unsigned link is needed for those resources.

This compiler covers observed download nodes. It does not infer every possible export button, generate missing signed URLs, or establish whole-site coverage.

## Manifest contract

The input is UTF-8 JSONL, one association per line:

```json
{"url":"https://example.com/report.pdf","name":"report.pdf","content_type":"application/pdf","expected_size":123456,"provenance":{"record_id":"123","field":"report"}}
{"url":"https://example.com/report.pdf","name":"report.pdf","content_type":"application/pdf","expected_size":123456,"provenance":{"record_id":"456","field":"report"}}
```

`url` is required. `name`, `content_type`, `expected_size`, `expected_sha256`, and `provenance` are optional. The two entries above download one URL and preserve both associations. Conflicting size/checksum/type expectations for the same URL are rejected before any transfer. Different URLs remain distinct even when their bytes are identical.

Names never determine filesystem paths. Each payload uses `files/<SHA-256-of-normalized-URL>.bin`; the original name and media type remain in the catalog. This avoids collisions and path traversal from source filenames. A nonempty expected media type is checked against the response type, allowing missing type or generic `application/octet-stream` transport. `image/jpg` and `image/jpeg` are treated as equivalent. This is not semantic file-format validation.

The full input byte hash, count, normalized associations, transfer contracts, and profile identity bind the generation. A changed manifest or access identity requires a new output directory. Exact duplicate JSON keys, nonfinite numbers, oversized lines, invalid URLs, and symlinked paths are rejected. Manifest import commits atomically; it does not retain a partially validated queue after an import failure.

## Bounds and resume

```sh
.venv/bin/magic-scraper download-batch runs/files.jsonl \
  --options examples/file-batch-options.json --out runs/downloads
```

Repeat the same command/output to resume. Options can change execution bounds without changing the source contract:

| Option | Meaning |
|---|---|
| `max_files_per_run` | Maximum transfer tasks attempted, including blocked/failed attempts. |
| `max_requests` | Shared request budget across child downloads, including robots requests. |
| `max_total_bytes` | Per-run counted-response-byte stop threshold; includes file chunks and retained robots metadata, not all wire traffic. |
| `max_file_bytes` | Maximum allowed individual payload size. |
| `max_output_bytes` | Cumulative partial/completed payload bytes. SQLite, manifests, receipts, and derived catalogs are additional disk usage. |
| `max_seconds` | Network-work deadline; local input/file validation and catalog export are outside this deadline. |
| `max_manifest_bytes`, `max_line_bytes`, `max_items` | Input size and association limits; the manifest is scanned into SQLite without a full in-memory list. |
| `max_validation_seconds` | Time bound for local manifest/file validation. |
| `retry_failed` | Retry ordinary failed/blocked tasks after repair; retains Retry-After deadlines. |

The downloader receives data in 64 KiB chunks. One received chunk and bounded robots metadata can cross the transfer stop threshold; the report separates bytes received from bytes written. The output byte bound covers payload storage, not a physical disk quota. Transfers are sequential in this version. All completed files are rehashed on reuse, so local verification time grows with saved bytes.

Partial, budget-limited, busy, and cooled-down tasks can resume. Source changes, checksum mismatches, and expected size/type mismatches remain explicit and retain their artifacts. A new generation is required when source bytes or the contract need replacing. The queue does not silently rewrite a completed file or spend indefinitely retrying a permanent failure.

`access_profile`, `profiles_dir`, exact `allowed_hosts`, `allow_private`, `respect_robots`, `timeout`, `delay`, `retries`, and `allow_html` use the existing v3 policies. Each manifest URL is an explicit target; redirects still require scope/profile permission. Profiles and manifests are private local plaintext, not encrypted storage. Completed local reuse makes no freshness claim about the remote URL.

A15 adds `anonymous_redirect_hosts` for explicit CDN delivery: a separate HTTP client keeps source-profile cookies and headers off those hosts. Checksum-pinned files can resume through a refreshed signed URL after validator checks; the full expected SHA-256 must still match. [HUB.md](HUB.md) explains the integrated Hub use. HTTP cookie updates no longer clear persisted repair requirements by themselves.

## ArcGIS records to original attachments

First collect the selected FeatureServer records with the existing ArcGIS adapter, then supply that completed job:

```sh
.venv/bin/magic-scraper harvest --recipe examples/arcgis-attachment-source.recipe.json \
  --out runs/attachment-source
.venv/bin/magic-scraper harvest-attachments \
  --spec examples/arcgis-attachments.json --out runs/attachments
```

The sample selects three IDs observed in Esri's public DamageAssessment service during verification. Public sample contents can change; the IDs are an example, not a permanent expected dataset.

The adapter:

1. Locks the source job and verifies the complete JSONL export against record hashes, counts, and its receipt. It validates the initial ArcGIS ID hash, record-key membership, and both reconciled ID sets.
2. Reads layer metadata and lists attachments for each selected OID through `/<oid>/attachments?f=json`. Each complete list commits atomically with its metadata hash. A false `hasAttachments` value yields explicit zero-file coverage after verification.
3. Builds a private file manifest containing each original `/<oid>/attachments/<attachmentId>` URL, name, type, advertised size, source hash, OID, attachment ID, and raw attachment metadata. It does not request image resizing.
4. Acquires the files through the shared durable queue. Request, byte, and time budgets span inventory and download phases.
5. Repeats the metadata inventory after download. Changed attachment IDs, counts, names, sizes, or other returned metadata mark the generation `source_changed`; existing files remain intact.

`max_features_per_run` limits feature-list work across both passes; `max_attachments_per_feature` and `max_response_bytes` bound individual responses. Missing lists, ArcGIS error envelopes inside HTTP 200, duplicate attachment IDs, invalid sizes, and explicit truncation never become successful empty inventories. ArcGIS authentication errors 498/499 persist a route repair requirement. The first implementation supports FeatureServer layers, current versions, and profile authentication. MapServer attachments and historical/geodatabase-version byte contracts remain separate work. A29 adds [scoped native credentials, explicit private query delivery, verified repair and automatic scheduling](ASSOCIATED-RESOURCES.md); relationships and exports have their own supported contracts.

Acceptance covers attachments advertised for the **selected collected feature IDs**. Matching inventories are two observations, not a transactionally frozen server snapshot. ArcGIS's ordinary attachment lists do not provide content hashes; local SHA-256, HTTP framing, advertised size/type, and matching metadata cannot prove that same-size remote bytes stayed unchanged. Source-provided expected SHA-256 is supported by generic file manifests.

A30 also accepts `source_kind: "relations"` with a `layer_url` from a completed graph collected using `capture_attachment_metadata: true`. It validates graph/root checkpoints and catalogs, inventories selected non-root related nodes, and retains every incoming parent edge while transferring each URL once. See [graph-node contracts](ASSOCIATED-RESOURCES.md#graph-node-file-contracts). Manifest item, line, byte and time limits apply before export. New ArcGIS receipts correctly use `local_sha256_and_http_framing`; reuse repairs the earlier Git-hash label without changing payload bytes.

## Artifacts and MCP

- `files.sqlite3`: durable tasks, association inventory, source contract, and access state.
- `files.jsonl`: one full result/receipt reference per distinct URL.
- `associations.jsonl`: every manifest occurrence with provenance, task/file reference, and compact result evidence.
- `files/*.bin`, `.part`, `.download.json`: completed/partial bytes and individual integrity receipts.
- `report.json`: status, counts, bounds accounting, and full artifact receipts.
- ArcGIS adds `attachments.sqlite3`, `manifest.jsonl`, its source snapshot/inventory report, and the nested `downloads/` queue.

CLI exits 0 for accepted complete jobs and 2 for unfinished jobs. MCP adds `plan_file_downloads`, `download_file_batch`, and `harvest_arcgis_attachments`. Results return counts and artifact paths; file bytes are never packed into a tool response. The global MCP configuration is unchanged.

## Primary references

[Esri attachment lists](https://developers.arcgis.com/rest/services-reference/enterprise/attachment-infos-feature-service/) define feature associations and their metadata. [Esri original attachment resources](https://developers.arcgis.com/rest/services-reference/enterprise/attachment-feature-service/) stream content; omitting `w` requests the original size. [Scrapy's Files Pipeline source](https://github.com/scrapy/scrapy/blob/master/scrapy/pipelines/files.py) illustrates URL-derived storage and file receipts; v3 keeps its existing streamed byte checkpoints. [Hugging Face download documentation](https://huggingface.co/docs/huggingface_hub/guides/download) motivates a future revision-bound repository manifest adapter; that adapter is not implemented by a14.

## Bulk attachment inventories — a31

Use `inventory_strategy: "auto"` or `"bulk"` in a new attachment generation to enable batched parent counts, resumable attachment offsets and terminal checks. Missing/zero parents receive independent per-feature confirmation. A second pass must match before acceptance. The strategy, bounds, canonical/private evidence, sanitized exports and capability fallback are documented in [BULK-ATTACHMENTS.md](BULK-ATTACHMENTS.md).
