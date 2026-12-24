# Durable API collection — 3.0.0a10

The collection pipeline turns a concrete GET or supported read-only JSON POST API into a local, resumable job. Its SQLite database is authoritative; JSONL is a complete export of committed records. The existing discovery graph and legacy v2 adapters remain separate.

## Three entry points

1. `magic-scraper harvest URL --out DIRECTORY` infers supported record and pagination shapes at runtime.
2. `magic-scraper compile-api CATALOG --operation ID --out RECIPE` converts a discovered GET or supported captured GraphQL/SODA3 query. Other JSON POSTs require `--read-post`. Then run `harvest --recipe RECIPE --out DIRECTORY`.
3. MCP `compile_api_recipe(operation)` returns a typed recipe; `harvest_api(request, output_dir)` collects or resumes it.

Compilation does not claim independent replay validation, authenticated access, minimal headers, UI/API parity, or full source completeness. Those remain separate acquisition capabilities.

## Recipe fields

| Field | Meaning |
|---|---|
| `url` | Concrete HTTP(S) endpoint and initial query filters. |
| `adapter` | `auto` (default), `generic`, `arcgis`, `socrata`, or `tableau`. Matching platform URLs select [ArcGIS](ARCGIS.md) or [Socrata](SOCRATA.md) acquisition contracts; published views select [Tableau](TABLEAU.md). |
| `tableau` | Optional published sheet, worksheet, data kind/table, categorical filters, and native parameter values; see [TABLEAU.md](TABLEAU.md). |
| `method` | `GET` (default) or `POST`. |
| `read_only` | Explicit read-only declaration required for ordinary JSON POST; GraphQL must select a parsed query operation. |
| `request_ref`, `json_body` | POST requires exactly one: a captured private template hash or an explicit JSON object. Neither is accepted for GET. |
| `page_body_path`, `cursor_body_path` | POST JSON Pointers to the body position or cursor. GraphQL pagination paths must be inside `/variables/`. |
| `limit_body_path` | Identifies a body page-size variable; the observed value is preserved. This release does not use `page_size` to override it. |
| `row_path` | JSON Pointer to the record array; `""` means the root array. Omit for inference. |
| `item_path` | Optional pointer inside each array item, such as `/node` for GraphQL edges. |
| `key_paths` | Stable key fields relative to each record. Multiple paths form a composite key. Omit to try common ID fields. |
| `required_fields` | Fields that must be present and populated in every collected record. Zero and false are valid values. |
| `pagination` | `auto`, `single`, `next`, `cursor`, `offset`, `page`, or `link`. |
| `next_path` | Response pointer to a continuation URL/token; required for explicit `next` or `cursor` mode. |
| `page_param`, `limit_param` | Query parameter names for page/offset position and requested page size. |
| `cursor_param` | Query parameter for cursor replay; default `cursor`. |
| `page_size` | Page size used when explicitly setting a limit parameter; default 500. An observed limit is otherwise preserved. |
| `start` | Starting position for explicit page/offset collection; defaults to 1 for page and 0 for offset. |
| `total_path` | Pointer to an integer total for the selected query. Common names are inferred. |
| `expected_count` | Independently expected record count. It must agree with source total metadata when both exist. |
| `has_more_path` | Optional boolean continuation signal. Contradictions are errors. |
| `snapshot_path` | Optional response marker expected to remain stable. Marker equality is evidence, not a universal snapshot guarantee. |
| `source_operation_id` | Optional linkage to the discovered API catalog entry. |

Use JSON Pointer escaping: `~1` means `/` in a property name, and `~0` means `~`. There is no arbitrary expression evaluation. The compiler translates supported discovery paths such as `$.data.items` and `$.data.edges[].node`; ambiguous paths require explicit pointers.

Examples:

```sh
magic-scraper harvest 'https://example.com/api/items?category=tools' \
  --pagination offset --page-param offset --limit-param limit --page-size 500 \
  --row-path /data/items --key /id --require /name --total-path /meta/total \
  --out runs/tools
```

```sh
magic-scraper harvest 'https://example.com/api/search?category=tools' \
  --pagination cursor --next-path /pagination/nextCursor --cursor-param after \
  --row-path /results --key /id --out runs/search
```

## Automatic inference

The initial recipe recognizes numeric `$offset`, `offset`, `skip`, `page`, `_page`, and `pageNumber` parameters. It starts offset collections at zero and page collections at one unless `start` is explicit. This avoids treating a discovered middle page as a full dataset. Ambiguous `start` parameters and nonnumeric `page` values are preserved as filters; choose explicit pagination if needed.

Response inference supports common record-array names, next URLs, `next_cursor`/`nextCursor`, Link-header continuation, integer page metadata, and common total fields. A two-element `[pagination_metadata, records]` envelope is recognized, including the World Bank country API shape. Multiple plausible record arrays produce a request for an explicit `row_path` in the job's failure reason, rather than silently choosing the largest array.

Inferences remain visible in the report. Parameter inference is validated by subsequent responses: repeated URL/cursor loops, repeated rows, missing keys, changed totals, and nonprogress stop collection. If an inferred parameter does not match a service's contract, correct the recipe and start a new job. This release does not perform arbitrary parameter fuzzing. Supported POST requests can be replayed through an explicit collection recipe; discovery probes still only replay GET.

POST inference recognizes root or `/pagination` integer offset/page fields and selected response/body cursor shapes. GraphQL uses the selected query's syntax tree, aliases, and fragments to bind a connection's `after` variable. Response metadata supplies the continuation and total. Captured offsets/pages reset to the beginning; captured GraphQL cursors reset to null. Fixed request fields remain unchanged. See [POST-GRAPHQL.md](POST-GRAPHQL.md) for the detailed contract and ambiguous-case handling.

Offset advances by the number of returned rows, so a server-side page-size cap does not by itself skip records. A short page alone is not the stop condition. Page/offset collection ends on an explicit terminal signal, an empty page, or the selected count being reached. Next/cursor/Link collection follows its continuation until termination and then reconciles the count. A declared total remains a source assertion, not independent ID-universe proof.

## Persistence and failure behavior

Each page is decoded and validated before a short SQLite transaction inserts new records, records page evidence, and advances the cursor together. Network operations happen outside that transaction. WAL mode and `synchronous=FULL` protect committed checkpoints. A file lock prevents simultaneous writers to one job directory.

The collector deduplicates by stable record key when available. Identical repeats are counted; changed values for an already committed key stop the job. Without a stable key, records use their page positions so identical values remain separate rows. Repeated whole pages without keys are ambiguous and stop with an explicit reason.

Required-field failures, API error envelopes, invalid JSON, duplicate JSON object keys, source changes, out-of-scope continuations, and changed query filters never become successful completed jobs. Known write-route patterns and unresolved/redacted API requests are rejected. Scope/private-address controls and robots behavior follow the discovery transport, including its documented DNS-pinning limitation.

On resume, the first committed page is fetched again. Its records and selected metadata must match the saved anchor before the pending cursor runs. This catches some source changes, but cannot prove that unseen or later pages remained unchanged. For a true snapshot, a platform adapter must validate the source's snapshot/version contract.

Transient HTTP failures leave the current page pending, with a durable failure counter and cooldown. Transport retries are bounded; repeated failures reach `failed` after `max_page_failures` failed invocations (default 5). Retry-After persists across runs. `--retry-failed` resets the counter after the underlying issue is addressed, without changing the recipe or ignoring the cooldown.

Changing source URL, filters, selected paths, stable keys, expected count, or pagination strategy changes the recipe hash and requires another job directory. Operational budgets can change during resume. An existing completed job exports its committed local data without fetching a new remote snapshot; choose a new directory for a fresh collection.

## Artifacts and limits

- `job.sqlite3`: all committed records, page hashes/counts, cursor state, failure history, and immutable recipe identity. Internal request URLs, POST bodies, and cursors are necessary for replay and may contain sensitive values; the database is created with owner-only permissions and is not encrypted.
- `records.jsonl`: every committed record, one JSON value per line. It is not a truncated MCP preview. Export streams records from SQLite and verifies their saved hashes.
- `job.json`: redacted recipe, counts, continuation state, evidence dimensions, failures, metrics, and dataset hash/paths. It contains no record preview.
- `job.lock`: local writer coordination.

Defaults: 1,000 pages and 3,000 HTTP requests per invocation; 1,000,000 cumulative records; 10 GiB of cumulative JSONL record bytes; 5 MB per response; 1 GiB of counted HTTP response data per invocation; 300 seconds for the acquisition phase; 15 seconds per request. JSON parsing holds one bounded page, not the full dataset. Transport response caching is cleared after each page.

Row/output budgets do not split a page and advance past its unsaved remainder. The page remains pending; raise the budget to continue. SQLite/index/WAL overhead and JSONL export are additional disk use. Response and transfer counters follow the existing transport's decoded/capped-body accounting, not a complete wire-byte meter.

Database integrity checks, anchor parsing/transaction work, and final export include synchronous local operations. Export is outside the acquisition deadline and currently regenerates the complete JSONL from SQLite on each invocation. It uses bounded memory but can be expensive for very large repeated partial runs. Partitioned/incremental export is a future optimization; direct-file downloads already have their separate byte-level checkpoint path.

## Interpreting results

| Dimension | Values and interpretation |
|---|---|
| `status` | `complete`, `partial`, `incomplete`, `failed`, or `busy`. |
| `coverage` | `expected_count_matched`, `pagination_exhausted_unverified`, `single_response_only`, or `partial`. |
| `snapshot_consistency` | `unverified`, `observed_marker_consistent`, or `source_changed`. |
| `deduplication` | Stable record key, or page-position identity preserving identical values. |
| `terminal_reason` | The observed stop signal, distinct from a transport success code. |

Count agreement is weaker than reconciliation against an authoritative ID universe. A marker's stability is weaker than a verified source snapshot contract. No result means the entire website was collected.

A7's [ArcGIS adapter](ARCGIS.md) adds `id_universe_reconciled` coverage, with separate initial/final ID inventories and per-batch exact-ID checks. Its snapshot evidence remains separate. Generic job behavior and old non-ArcGIS job identities are preserved.

A8's [Socrata adapter](SOCRATA.md) adds SODA2.1 GET and SODA3 POST, source-ID traversal, count/metadata checks, and a second ID/version inventory. It owns query ordering/page windows and adds `id_and_row_version_reconciled` coverage with a separate count of rows that supplied version evidence. Generic pagination fields above do not override that platform contract. Old generic Socrata jobs should keep `adapter: "generic"`; use a new directory to adopt the adapter.

Automatic UI exploration and the [named profile bridge](SESSIONS.md) are now available. Use `--profile` to supply scoped cookies and observed authorization headers; jobs bind to that profile identity. Access failures preserve committed rows and cursor state. After bounded profile repair, repeat the collection command to resume. Readiness does not prove HTTP compatibility, remote account identity, or snapshot consistency. Remaining work includes operation-specific header and body-token refresh contracts, UI/API parity, platform-specific completeness adapters, resumable export jobs, measured challenge adapters, and distributed scheduling.

A9 adds Tableau reader-page acquisition and `reader_pages_and_count_reconciled` coverage. Summary, worksheet-underlying, and data-source modes remain distinct. Browser sessions are recreated on resume, with full committed-prefix replay before appending. The final comparison uses another reader, not independent business identifiers. `tableau-field-profile.json` reports field population without contact previews.

A10 adds [collection batches](BATCHES.md): immutable manifests of supported recipes, per-child durable jobs, shared acquisition budgets/cooldowns, combined JSONL with provenance, and cross-partition overlap/conflict measurements. `HarvestOptions` contains the common per-child settings; `HarvestRequest` adds its recipe. Existing job identities and formats are preserved.
