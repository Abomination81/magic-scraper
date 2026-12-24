# ArcGIS layer collection — 3.0.0a7

The adapter collects a selected FeatureServer or MapServer layer/table using its declared numeric object-ID field. It compares count and ID inventories, fetches the exact requested IDs, and reports membership reconciliation separately from source snapshot consistency. No Esri Python SDK or new dependency is required.

## Discovery and entry points

The discovery crawler recognizes service and layer resource URLs and requests JSON metadata. Service `layers` and `tables` become graph resources; each queryable layer exposes a candidate `/query` operation. Published item metadata and nested Web Map `operationalLayers` can reveal service URLs. Related-table metadata is followed within the configured scope/depth. `hasAttachments` adds an unresolved attachment-query declaration, not a claim that attachment files were collected.

Compile a discovered `/query` with `compile-api`, or pass a layer URL directly:

```sh
magic-scraper harvest 'https://your-host.example/arcgis/rest/services/Data/FeatureServer/0' \
  --require /attributes/name --out runs/layer
```

`adapter: "auto"` selects ArcGIS for matching GET layer URLs. `adapter: "arcgis"` requires one. `adapter: "generic"` retains generic collection semantics. Explicit POST requests stay on the generic collector unless an unsupported ArcGIS adapter is explicitly requested. MCP uses the existing `harvest_api` and `compile_api_recipe` tools.

Cross-host service references appear as deferred evidence unless that host is allowed. Add `--allow-host` and matching profile-origin grants where needed. Session cookies/headers, access gates, robots matching, scope checks, request/byte/time budgets, and retry behavior use the existing transport. No authentication or access bypass is introduced.

## ID-first acquisition

1. Read metadata, validate a numeric OID field and query capability, and read the count for the selected filters.
2. Persist an ID inventory in SQLite. Large partitions split by numeric OID range. When supported and needed, ordered one-record queries establish tighter bounds; otherwise partition the signed 64-bit range. Missing/capped ID responses split further. There is no assumption that `returnIdsOnly` is unlimited.
3. Fetch batches of known IDs. The starting batch size is bounded by the recipe's `page_size`, layer `maxRecordCount`, and 500 IDs; URL length can reduce it further. Missing/capped/truncated responses shrink the batch. A missing singleton, extra ID, duplicate ID, or malformed feature stops the job.
4. Commit records and page evidence atomically. The remaining work is a SQL join between the inventory and committed record keys, so a crash cannot advance past unsaved features. Resume verifies the inventory checksum/key mapping and replays the original first-page request with its fixed filters.
5. Read metadata/count again, build a second partitioned inventory, compare ID membership, and recheck metadata/count before declaring `id_universe_reconciled`.

ID lists and range work are persisted separately for initial and verification phases. Inventory stages can resume after request/time budgets. Each parsed response is bounded; SQLite iteration avoids loading the complete persisted inventory into Python. This milestone does not establish a million-row throughput or process-memory benchmark.

## Filters and data shape

`where`, `objectIds`, time/spatial filters, version/historic-moment selection, and supported geometry/output controls are preserved. A selected `objectIds` list restricts the initial query; feature requests use subsets of that inventory. Business SQL is sent to the read query endpoint; it is never interpolated into local SQLite.

Observed `resultOffset`, `resultRecordCount`, continuation tokens, and sort controls are removed from the collection request. They describe an observed page; the adapter collects the entire selected filter and writes records in numeric OID order. Default `where` is `1=1`. `outFields` defaults to `*`; if fields are selected, the OID field is added for identity verification. `returnGeometry` defaults to true and can be explicitly false.

JSONL records retain the full Esri feature shape, including `attributes` and requested `geometry`. Use required-field pointers such as `/attributes/name`. The adapter supplies `/features` and `/attributes/<OID field>`; conflicting row/key/pagination paths are rejected. Geometry is Esri JSON, not converted GeoJSON. `arcgis-layer.json` preserves field definitions, coded domains, geometry metadata, and other returned layer metadata with common credential fields redacted.

Aggregated/distinct queries, tiled results, unknown nonempty query options, duplicate parameters, and hashed/string unique-ID modes need a separate contract and are rejected. The current OID SQL identifier must be an ordinary ASCII field name. Form-encoded ArcGIS POST, joins requiring qualified identifiers, dynamic layers, attachment bodies, related-record collection, raster/image/tile services, and export jobs remain later work. Declared related tables can each be collected through their own layer recipe.

## Budgets and continuation

| Setting | Default / behavior |
|---|---|
| `arcgis_partition_size` / `--arcgis-partition-size` | 10,000 expected IDs per inventory request; configurable 1–100,000. Smaller server limits trigger further splits. |
| `max_inventory_ids` / `--max-inventory-ids` | 10,000,000 IDs in the selected query. A higher source count stops before inventory; raising the limit resumes. Both initial and verification copies consume disk. |
| `page_size` | 500 requested feature IDs, reduced by layer/URL/server limits. |
| `max_pages` | Successful feature batches per invocation; metadata/inventory calls use the shared request/time/byte budgets. |
| Other collection limits | Existing record, output-byte, response-byte, total-response-byte, request, time, and local writer-lock controls remain active. |

For larger datasets, raise `--max-records` as well as the appropriate inventory/output/request budgets. SQLite indexes, both ID inventories, and WAL files consume additional disk beyond JSONL record-byte limits. Unavailable ordering on sparse ID ranges can require many count queries; remaining partitions persist when budgets expire.

Oversized feature/ID responses cause smaller requests; an individual feature still must fit the response cap. Metadata/count/anchor responses must fit their configured cap. The first-page anchor can reject a resumed run if the server now returns a smaller capped response than the originally committed batch. Redirects require an explicit new endpoint; bodies are not redirected or retried as writes.

Non-ArcGIS GET and POST job hashes remain compatible with a3–a6. An older generic ArcGIS job must be resumed with `--adapter generic`. Switching it to ID-first acquisition requires a new directory. Existing completed jobs re-export local committed data without refreshing the remote source; use a new directory for another snapshot.

## Reading evidence

- `coverage: id_universe_reconciled` means records matched the saved initial inventory and a second inventory with the same selected filters. Counts and returned IDs are source assertions, stronger than an exhausted pagination loop but not independent ground truth.
- `adapter.phase` identifies inventory, features, verification, or completion. A hash reported during partial inventory covers only its committed IDs. `id_universe_reconciled` remains false until verification finishes.
- `snapshot_consistency` is `unverified` without an edit marker; `observed_edit_marker_consistent` means observed metadata stayed stable. It does not prove atomicity or catch every value-only change.
- A requested `historicMoment` requires an advertised capability and is reported as `historic_moment_requested_supported`. This is an observed service contract, not an independently proven snapshot implementation.
- Inventories can span multiple requests/invocations. Records changing after an inventory range was read remain a concurrency limit; a transactional source snapshot is needed for stronger guarantees. Count/schema/edit-marker changes, first-page changes, and detected ID-membership changes stop explicitly.

The test fixture covers 2,507 sparse IDs, capped ID/feature responses, request-budget and forced-process-kill resume, exact set reconciliation, a same-count ID swap, malformed/extra/missing IDs, changed schema/edit marker, preserved filters, empty datasets, 64-bit IDs, response caps, checkpoint tampering, and service/Web Map discovery. A public Esri States sample returned 51 records across six batches, with matching initial/final IDs and unverified snapshot consistency.

Protocol references: [Feature-layer queries](https://developers.arcgis.com/rest/services-reference/enterprise/query-feature-service-layer/), [layer metadata](https://developers.arcgis.com/rest/services-reference/enterprise/layer-feature-service/), and [map-layer queries](https://developers.arcgis.com/rest/services-reference/enterprise/query-map-service-layer/).

## Scoped access and renewal

Core row collection supports scoped source bindings, exact adapter-generated read authorization and verified session repair. See [native access](NATIVE-ACCESS.md) for preparation/probe contracts, checkpoint identity and supported phases. Related/attachment pipelines retain their existing access behavior.

## Form POST sources (a28)

Use `method: "POST"` and a string-valued `form_body`, as in [the selected-states example](../examples/arcgis-form-states.recipe.json). Captured form templates use `request_ref` plus `body_encoding: "form"`. Native requests preserve the selected filters while collecting metadata, counts, complete IDs and exact feature batches. [Native access](NATIVE-ACCESS.md) documents private parameter credentials, verified renewal and current limits.
