# ArcGIS related-record graphs

`harvest-related` and MCP `harvest_arcgis_relationships` follow relationships declared by an ArcGIS FeatureServer or MapServer. Start with a completed, ID-reconciled V3 collection. The collector uses native `queryRelatedRecords`, so it can follow published one-to-many and many-to-many relationships without inventing join keys.

```sh
.venv/bin/magic-scraper harvest 'https://sampleserver6.arcgisonline.com/arcgis/rest/services/ServiceRequest/FeatureServer/1' --out runs/comments
.venv/bin/magic-scraper harvest-related --spec examples/arcgis-relationships.json --out runs/related
```

The example sets `source_dir` to `runs/comments` and traverses two hops. Paths resolve from the working directory. The MCP operation accepts the same typed request plus `output_dir`. No new runtime dependency is required.

## Graph and discovery

Normal API discovery now records published `queryRelatedRecords` candidates and related table metadata. Candidate URLs retain an unresolved `{objectIds}` placeholder: discovery does not guess record IDs or execute arbitrary relationship requests. Collection starts from the selected source inventory.

Nodes are identified by layer URL and integer object ID. Every directed edge retains the source layer/ID, relationship ID, target layer/ID, full-record hash and verification state. Shared children are stored once, while all parent associations remain. Breadth-first traversal assigns minimum depth and prevents cycles from expanding forever.

The original seed records remain in `seeds.jsonl`. `records.jsonl` contains full records actually returned by relationship calls, wrapped with layer, object ID, minimum depth and response geometry context. A seed reached through a cycle can also appear there. A seed with no incoming relationship result appears only in `seeds.jsonl`. This preserves the distinction between the original acquisition and subsequent observations.

All attributes are requested with `outFields=*`; geometry and Z/M coordinates are requested. Actual server responses are retained. A related endpoint may omit empty geometry while a normal query returns NaN coordinates; V3 does not manufacture geometry to hide that difference.

## Completeness and verification

For each source record and declared relationship, the collector covers the signed 64-bit object-ID domain with bounded partitions. Explicit transfer-limit flags, byte-truncated responses, or responses reaching the advertised record cap cause range splitting. Observed IDs guide splits when available; otherwise the range is bisected. Offset pagination is not required.

When `supportsAdvancedQueryRelated` is advertised, native counts are checked before and after each relationship scan. Older services use explicit transfer-limit markers and advertised caps, followed by a second pass over every completed partition. `count_evidence` and `scans_with_native_count` disclose which evidence exists. A service silently returning fewer records than its advertised cap without a truncation flag cannot be proven complete in the legacy mode.

The second pass compares every ID and full record body, including geometry context. Missing records, changed values, swapped IDs, inconsistent shared children and metadata changes prevent acceptance. Layer schemas, relationships and available edit markers are rechecked before completion. These observations do not provide an atomic remote snapshot, especially on services without edit markers or native counts.

`accepted: true` means all declared relationships within the requested depth from the selected seeds have passed the adapter's checks. It does not mean the entire database or website has been acquired. `frontier.jsonl` records pending work and depth-bound nodes. A depth boundary is an explicit scope boundary, not an error. Extending depth changes the collection contract and needs a new output directory.

## Resume and access

SQLite commits each range's records, edges, new frontier nodes and verification progress atomically. A killed CLI resumes the committed frontier. Limits on requests, response bytes, total response bytes, run time, nodes, edges, layers, relationships per layer, ranges and record bytes stop work without claiming completion. Raise the relevant limit and rerun the same command. Malformed responses or changed source contents require a new output generation.

The source snapshot, depth and access-profile identity bind the checkpoint. Source and output locks prevent concurrent mutation. Profile repair with the same identity can resume protected routes; unresolved authentication failures remain gated and Retry-After deadlines persist. Public metadata reads can still occur while a protected relationship route is gated. Credentials and values are never included in access summaries. Profile/data files retain the existing private-plaintext storage model.

Current historical/versioned sources, hashed object IDs and credential-bearing query URLs are rejected. Use a supported current source and an existing scoped access profile. Related layer URLs stay within the same advertised service; existing host, private-address, robots and profile-origin controls still apply.

Completed local reuse validates the source and checkpoint without new requests. It reuses the saved observation rather than asserting current remote freshness. Create a new output generation for a fresh observation.

## Artifacts and reconciliation

| Artifact | Contents |
| --- | --- |
| `relations.sqlite3` | Durable nodes, edges, scans, ranges, metadata and contract |
| `records.jsonl` | Deduplicated related records with `_relation` provenance |
| `edges.jsonl` | Every directed source/relationship/target association |
| `seeds.jsonl` | Original source records |
| `layers.jsonl` | Observed normalized schemas and relationship metadata |
| `frontier.jsonl` | Pending and depth-bound nodes |
| `scans.jsonl` | Per-parent relationship status and native count evidence |
| `report.json` | Acceptance, counts, bounds outcome, source identity and artifact hashes |

Managed dataset reconciliation detects `relations.sqlite3`, locks it, validates graph/range/record invariants and checks the JSONL export against its checkpoint. Comparisons operate on the underlying record while retaining relation provenance. Comparing `records.jsonl` alone as an unmanaged file checks that file only; it does not validate graph completeness. Graph association differences are represented in `edges.jsonl`; record equality alone does not imply equal edges.

`max_output_bytes` limits related-record JSONL bytes, not SQLite, seed/edge catalogs, filesystem overhead or temporary exports. Node, edge and range bounds limit their counts separately. Response decoding is bounded by `max_response_bytes`; Python/native allocations are not a hard memory sandbox. Validation has its own deadline; exports occur outside the network collection deadline. Transfers are sequential.

## Primary API contracts

- [Feature-service related queries](https://developers.arcgis.com/rest/services-reference/enterprise/query-related-records-feature-service/)
- [Map-service related queries](https://developers.arcgis.com/rest/services-reference/enterprise/query-related-records-feature-service-layer/)
- [Feature layer metadata](https://developers.arcgis.com/rest/services-reference/enterprise/layer-feature-service/)

Esri's published contracts place `definitionExpression` on the related table. Count and pagination support are capability-dependent. V3 follows these declarations rather than assuming every server version implements them.

## Scoped sources and automatic acquisition — a29

Related reads can now inherit the exact credential contract of a reconciled source collection, including private query/form tokens. Only selected or graph-reached nodes and advertised same-service relationships receive derived grants. Source probes support bounded verified renewal; scoped failures and unrelated cooldowns persist. Add `"arcgis": {}` to a new acquisition workflow to schedule these jobs from observed metadata. See [associated-resource contracts](ASSOCIATED-RESOURCES.md).

A30 supports attachment handoffs from completed graphs. Enable `capture_attachment_metadata: true` for standalone collection or `arcgis.related_attachments: true` for automatic acquisition. This changes the graph contract and requires a new output generation when the old graph omitted the metadata. Separate per-layer queues validate nodes, incoming edges, catalogs and the original collection before deriving file reads. Root nodes keep their original collection attachment contract. The repair wrapper now keeps aggregate report JSON and checkpoint metadata consistent for downstream managed-dataset consumers.
