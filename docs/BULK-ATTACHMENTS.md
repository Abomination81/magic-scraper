# Bulk ArcGIS attachment inventories — a31

V3 can inventory selected parents through `queryAttachments`, reconcile counts and pagination, and resume without replaying committed pages. This works for original collection IDs and verified graph-node attachment queues. Original files still use the existing resumable downloader and supported extraction handoffs.

## Select a strategy

For a new acquisition workflow:

```json
{
  "arcgis": {
    "related_attachments": true,
    "inventory_strategy": "auto",
    "max_bulk_parents": 100,
    "max_bulk_page_size": 1000
  }
}
```

Add these fields to a complete acquisition spec; the fragment above is not a standalone spec. Standalone `harvest-attachments` accepts the same inventory options alongside its source directory/profile settings.

| Strategy | Behavior |
| --- | --- |
| `per_feature` | Existing default; one attachment list per selected parent on each pass. Preserves previous generation identities and bytes. |
| `auto` | Uses bulk only when attachment availability, query, count and pagination capabilities are explicitly advertised. Otherwise uses per-feature inventories. |
| `bulk` | Requires those capabilities; reports `bulk_attachment_capabilities_unavailable` when they are missing. |

Strategy is part of generation identity. Changing it requires a new output directory. An active bulk generation does not silently switch strategies after an inconsistent response. Raise execution bounds to resume bounded work; investigate a source-change result before starting a replacement generation.

Examples:

```sh
.venv/bin/magic-scraper acquire-site \
  --spec examples/acquisition-arcgis-bulk-auto.json --out runs/bulk-auto
.venv/bin/magic-scraper acquire-site \
  --spec examples/acquisition-arcgis-bulk-empty.json --out runs/bulk-empty
```

The first public example follows ServiceRequest comments to related request attachments; its layer lacks count capability, so it demonstrates automatic fallback. The second selects three observed IDs from Esri's public tutorial service, which advertises count support. These parents had no attachments at verification. Its explicit `respect_robots: false` applies to this API-only example: the host returned 403 for `/robots.txt` while its documented API remained readable. The initial blocked trial is retained separately. Both samples are mutable; neither establishes universal server compatibility or public nonempty-bulk completeness.

## What establishes completion

1. Batch only selected parent IDs on the original or graph-authorized layer. Native reads carry explicit IDs and `returnUrl=false` through the original scoped credential operation.
2. Fetch attachment counts. Reject foreign or duplicate parents, invalid counts and explicit truncation. Count responses may omit zero-attachment parents, so verify every omitted/zero parent through its ordinary per-feature list. A nonempty result stops the batch.
3. Page by actual attachment count, not group count or requested page size. Honor the observed layer maximum and configured page ceiling. Continue through silently shortened pages when no terminal flag is present. Reject duplicates, unselected parents, zero progress before the total, count overflows and contradictory transfer flags.
4. After reaching the count, request an empty terminal page at that offset. Extra results cannot be hidden by an understated count. Zero-total batches use their independently checked parent inventories instead.
5. Commit each batch's feature inventories only after all parent counts reconcile. Acquire files, then repeat the inventory and compare normalized membership and metadata. Changed data leaves the job unaccepted.

Counts, pages, empty-parent confirmations and normalized items commit to SQLite. Each restart checks hashes, selected membership, offsets, page cardinality, per-parent counts and committed feature bodies before new network traffic. Batch commits are atomic; partial pages and byte transfers survive an interrupted invocation. HTTP response truncation remains distinct from protocol pagination and never becomes an accepted page.

Declared `attachmentProperties` aliases normalize property/field-name pairs. Conflicting values are rejected. Other metadata is preserved. Server-generated URL fields do not define execution authority or stable inventory identity: file URLs are constructed from the validated layer, parent and attachment IDs.

## Bounds and artifacts

| Option | Default | Meaning |
| --- | ---: | --- |
| `max_bulk_parents` | 100 | Parents per new batch; hard maximum 200. |
| `max_bulk_page_size` | 1,000 | Requested attachments per page, also capped by layer metadata. |
| `max_bulk_pages` | 100,000 | Cumulative committed pages across both passes, including empty terminal pages. |
| `max_inventory_bytes` | 1 GiB | Logical checkpoint body bytes and exported inventory-evidence bound; not a disk/WAL or process-memory quota. |
| `max_features_per_run` | 1,000 | Parent budget shared across both passes and renewal attempts. A resumed batch reserves its parent count again. |
| `max_record_bytes` | 2 MB | Also bounds each assembled bulk per-parent metadata inventory. |

Existing request, response, file, time and manifest limits still apply. A pending batch needs enough remaining parent budget to resume; reducing the budget below that batch's size produces an explicit stop. Raising execution ceilings does not change generation identity. The legacy `feature_lists_this_run` report field records these parent budget units in bulk mode, not the number of HTTP requests.

- `attachments.sqlite3` retains private canonical JSON responses, their hashes, batch/page positions and normalized items. Canonical JSON hashes are local evidence, not source-published content checksums.
- `bulk-inventory.jsonl` exports sanitized count/page/empty-parent evidence with phase, batch, selected IDs and response hashes. Returned credential-bearing URLs remain sanitized in exports; private checkpoints retain original response values under existing filesystem protection.
- File provenance includes the initial bulk batch, page offset and response hash. Acquisition snapshots the inventory artifact, and `native-files.jsonl` links it through `inventory_artifact`. Graph files also retain their complete incoming-edge association artifact.
- Reports include requested strategy, selected mode, logical inventory body bytes and cumulative page count. Completed local reuse validates artifacts with zero network requests; it does not refresh the remote source.

Matching repeated inventories are two observations, not an atomic server snapshot. Local payload SHA-256, expected size and HTTP framing do not prove remote byte immutability without source checksums. Dense-page behavior, silent caps, renewal, restarts and corruption handling are verified locally; public trials separately cover capability fallback and confirmed empty parents.

Primary protocol references: [queryAttachments](https://developers.arcgis.com/rest/services-reference/enterprise/query-attachments-feature-service-layer/), [layer metadata](https://developers.arcgis.com/rest/services-reference/enterprise/layer-feature-service/), and Esri's [SDK attachment tests](https://github.com/Esri/arcgis-rest-js/blob/6b32d2da8302c79837c94361548466f1bd4406f9/packages/arcgis-rest-feature-service/test/attachments.test.ts). The SDK tests use mocked responses; V3's durable validation and completeness checks are independent additions.
