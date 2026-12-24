# ArcGIS associated acquisition — a31

V3 can carry a completed ArcGIS collection into attachment downloads and declared relationship traversal, including sources authenticated with private form/query tokens or selected headers. Add `"arcgis": {}` to a **new** acquisition workflow to schedule those jobs automatically from observed layer metadata.

```sh
.venv/bin/magic-scraper acquire-site \
  --spec examples/acquisition-arcgis-associated.json \
  --out runs/arcgis-associated
```

The public example selects two DamageAssessment feature IDs and the ServiceRequest comment table. These are mutable Esri sample services; their IDs and contents can change. Repeat the command to resume bounded work. Existing workflows that omit `arcgis` retain their original identity and behavior.

To follow attachments on related records, use `"arcgis": {"related_attachments": true}` in a new workflow. `examples/acquisition-arcgis-graph-attachments.json` demonstrates comments → service requests → original attachment files. It uses the same CLI command with that spec and a new output directory.

## Automatic handoffs

1. Discovery or browser capture produces a supported API read. Its selected records and ID inventory must reconcile before any associated job is scheduled.
2. A FeatureServer layer advertising `hasAttachments: true` produces one attachment job. Only the collected feature IDs are inventoried. Original files enter a durable queue; a second attachment inventory must match before acceptance.
3. A layer advertising relationships produces one graph job. Its published relationship IDs and same-service table IDs define the routes. Traversal retains shared and cyclic edges, partitions capped responses, and rechecks records, memberships and metadata within `arcgis.depth` (default 2).
4. Completed attachment queues feed one PDF extractor and one Parquet extractor when those formats occur. Other files remain downloaded originals. `native-files.jsonl` connects the acquisition job, source collection, selected feature, attachment, file task and payload hash. Extraction rows/pages retain file task IDs.
5. When `follow_record_links` is enabled, explicit URLs in related **record values** enter the frontier. Generated `_relation` provenance does not trigger unrelated full-table acquisition.
6. With `related_attachments: true`, graph collection captures attachment capability metadata and verifies it on its second pass. A completed graph schedules a separate attachment queue for each advertised layer containing selected related nodes. The queue validates the graph, original collection, records, edges and layer catalogs before any child request. Nodes already selected as roots remain the original collection's responsibility; `attachments: false` disables that root queue without disabling related-node queues.

The `arcgis` policy has `attachments`, `relationships`, `related_attachments` (default false for existing-workflow compatibility), `depth`, `token_transport`, bounded feature/node/edge/range/layer settings, `session_repairs` and `max_session_repairs`. Downloads use the workflow's download options. All network stages and preparation attempts consume the remaining parent request, observed-response-byte and time budgets. Transfer chunks can cross a byte threshold; these are accounting bounds rather than a wire-byte or process-memory sandbox.

## Graph-node file contracts

For standalone use, collect a new relationship generation with `capture_attachment_metadata: true`. Pass its directory to `harvest-attachments` with `source_kind: "relations"` and `layer_url` set to a verified numeric FeatureServer layer from `layers.jsonl`. The layer must advertise attachments and contain non-root related records. An old graph that omitted this metadata cannot be upgraded by changing its request in place.

The attachment source validates the complete graph checkpoint, node membership, every edge and layer catalog row, and the original root collection. Its separate `arcgis_graph_attachment_v1` descriptor binds the selected layer, graph dataset/checkpoint hashes, edge/layer hashes and selected-node inventory. For authenticated sources, the descriptor is signed with the original profile's local signing key. Child reads can use the original form/query/header credential contract without turning the graph into a new credential source.

Every incoming relationship is preserved in `downloads/associations.jsonl`; identical file URLs transfer once. Distinct URLs with identical bytes remain distinct files. `native-files.jsonl` points to the complete `association_artifact`, allowing extraction file IDs to join back to every parent edge and the original collection. Manifest generation enforces item, line, byte and validation-time bounds before accepting an export. A bound stop retains the inventory and can resume with higher execution limits.

The a30 repair wrapper commits its aggregate graph report to both the checkpoint and exported JSON. For an a29 graph whose repair wrapper left those reports inconsistent, run its original `harvest-related` request again: completed local reuse regenerates matching reports without fetching. This repairs report consistency; it does not add attachment metadata to an old graph.

## Scoped credentials and renewal

The source descriptor binds the original method, URL, form encoding/body, stable profile, credential binding, native collection contract, source hash and selected-ID hash. Credentials remain in the private profile. Associated reads register exact runtime requests for selected features and graph nodes. Unknown endpoints, different services, unadvertised relationships and changed source selections cannot borrow the binding.

A single private `token` or `apiKey` parameter uses `X-Esri-Authorization: Bearer …` by default for associated GETs. Esri documents this header for token authentication and notes ArcGIS Server support from 10.5.1. Existing observed authorization headers remain supported. See [Esri's HTTP authorization headers](https://developers.arcgis.com/documentation/security-and-authentication/reference/http-authorization-headers/).

For a server that requires a query token, explicitly select `token_transport: "query"`. The private value is appended only to a validated wire request; manifests, descriptors and logical download URLs stay credential-free. This choice is part of the saved contract and cannot be changed in place. There is no automatic placement fallback. Multiple parameter credentials or conflicting Esri header/parameter values are rejected.

Attachment descriptors are locally signed and bind the source, feature ID, attachment ID, expected size, name/type and delivery policy. They are issued from validated attachment inventories. A local signature proves the descriptor's origin within this profile; it is not a source-published file checksum. Same-origin attachment redirects require another observed delivery contract and stop. An explicitly allowed external delivery host uses the downloader's anonymous client.

Standalone `harvest-attachments` and `harvest-related` accept `session_repair` and `max_session_repairs` in their JSON specs. Acquisition uses a uniquely matching entry from `arcgis.session_repairs` or the collection's `harvest.session_repair`. Preparation must use the same profile/host scope and independently probe the original collected source operation, including its form template. A probe for another API is insufficient.

HTTP or JSON 498/499 errors become source-operation authentication failures. Verified renewal can resume metadata, graph traversal or saved file ranges. Failed renewal retains prior credential material and committed data. Unrelated operation gates and cooldowns survive. If renewal consumes the last file-attempt allowance, its verified handoff persists for the next invocation. `retry_failed` alone cannot clear scoped authentication gates.

`report.json` contains native phase counts, aggregate request/byte totals and child queue results. `associated-session-repair.json` retains the latest 20 renewal receipts. Acquisition reports sanitize repair details; inspect the child artifact for the full receipt. Native phase counts cover associated metadata/graph requests; file transfer phases are reported by the individual download receipts.

## Coverage and limits

Attachment acceptance concerns advertised files for selected original collection IDs or the selected non-root nodes of a verified graph. Relationships concern the advertised graph within the requested depth. Unknown attachment capability is reported instead of treated as an empty inventory. Historical/geodatabase-version child reads, referrer-bound tokens, arbitrary signed protocols and blanket same-host credential forwarding remain unsupported.

ArcGIS attachment metadata often has no content hash. V3 checks local SHA-256, framing, size/type, validators and repeated inventories, but cannot prove unchanged same-size remote bytes without source integrity evidence. Two observations are not an atomic remote snapshot. Completed reuse validates local artifacts and does not refresh remote data.

A30 corrects an earlier receipt-label error: a native ArcGIS grant does not imply Git SHA-1 verification. New downloads report `local_sha256_and_http_framing`; direct/file-queue reuse corrects older labels after validating the local payload. Previously frozen acquisition snapshots retain their historical receipts. Hub Git-object verification is unchanged.

The implementation follows the endpoint contracts in Esri's [attachment reader](https://github.com/Esri/arcgis-rest-js/blob/main/packages/arcgis-rest-feature-service/src/getAttachments.ts), [relationship query](https://github.com/Esri/arcgis-rest-js/blob/main/packages/arcgis-rest-feature-service/src/queryRelated.ts), and [attachment query](https://github.com/Esri/arcgis-rest-js/blob/main/packages/arcgis-rest-feature-service/src/queryAttachments.ts). A31 adds capability-gated bulk `queryAttachments` inventories with durable count/page reconciliation. Select `inventory_strategy: "auto"` or `"bulk"` for a new generation; the default remains `"per_feature"`. See [bulk inventory contracts and bounds](BULK-ATTACHMENTS.md).
