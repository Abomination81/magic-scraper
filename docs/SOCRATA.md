# Socrata discovery and collection — 3.0.0a8

V3 recognizes Socrata dataset pages and metadata, discovers SODA endpoints, and collects supported row queries through SODA2.1 GET or SODA3 JSON POST. It uses durable row-ID traversal, source counts, and a second ID/version pass. This joins the existing recovery → site map → API discovery → collection workflow.

## Run

```sh
magic-scraper discover 'https://soda.demo.socrata.com/d/4tka-6guv' --out runs/socrata-map
magic-scraper harvest --recipe examples/socrata-earthquakes.recipe.json \
  --max-pages 2 --out runs/socrata-earthquakes
magic-scraper harvest --recipe examples/socrata-earthquakes.recipe.json \
  --out runs/socrata-earthquakes
```

The public demo contained **10,821 rows** on November 1, 2026. These are historical sample records, not a current earthquake feed. The actual verification stopped after 2,700 rows at its request budget and resumed to all 10,821, with matching row IDs and available `:updated_at` values. Future source changes can alter this count.

Automatic adapter selection recognizes:

| URL | Collection behavior |
|---|---|
| `/resource/abcd-1234.json` | SODA2.1 GET row queries. |
| `/api/views/abcd-1234` or `.json` | Read dataset metadata, then collect through SODA2.1. |
| `/api/v3/views/abcd-1234/query.json` | SODA3 POST row queries. A bare URL starts with `SELECT *`; the adapter chooses POST even when the input recipe defaults to GET. |

Use `adapter: "socrata"` explicitly or keep `auto`. An existing generic Socrata job must keep `adapter: "generic"` or use a new directory. Changed filters/projections/recipes require a new job. Budgets can increase on resume.

## Discovery and authenticated POST

A dataset-shaped page URL plus Socrata markup leads to its scoped metadata URL. Valid tabular metadata adds SODA2.1 and SODA3 operations to the catalog and declares the CSV export path in the graph. Discovery does not execute an export job. Static discovery probes remain GET-only.

The explorer recognizes supported SODA3 SELECT bodies at the matching endpoint. A successful record-bearing browser response saves the private request template. `compile-api` accepts that template without the generic `--read-post` override. A captured middle-page query becomes a full collection of the same selected fields and filter:

```sh
magic-scraper explore https://your-portal.example/d/abcd-1234 \
  --profile portal --out runs/socrata-ui
magic-scraper compile-api runs/socrata-ui/api-catalog.json \
  --operation OPERATION_ID --out runs/socrata.recipe.json
magic-scraper harvest --recipe runs/socrata.recipe.json \
  --profile portal --out runs/socrata-data
```

Prepare `portal` through the [session workflow](SESSIONS.md) first. Profiles now retain observed, origin-scoped `X-App-Token` headers alongside existing supported credentials. Templates and profiles remain private local files, **not encrypted**. Keep a custom requests directory consistent across capture, compilation, and collection.

[SODA3 requires authentication or an app token](https://dev.socrata.com/docs/endpoints). A public page alone does not supply that access: the tested demo guest profile captured no app-token header, and the SODA3 query returned `forbidden`. This milestone proves the SODA3 profile/capture/compile/collection path on a controlled HTTP/browser service; it does not claim a successful live authenticated Socrata account download.

## Supported query contract

- Simple field lists, `*`, or `:*`; identifiers use ordinary ASCII field names, optionally prefixed with `:`. The collector adds system row ID and update time. Star projections go first, as required by the live query service.
- Optional WHERE predicate. SODA2.1 `$select`, `$where`, `$q`, or a standalone `$query` are supported. Full `$query` cannot be combined with separate selection/filter/search options.
- SODA3 `query` and a `parameters` object. Parameters pass through unchanged; this is not parameter-name/type inference.
- Captured ORDER BY, LIMIT, OFFSET, and SODA3 `page` describe the observed page. The adapter replaces them with ascending `:id` traversal from the beginning. It collects the entire filtered result, not the original top-N/window. Output order is by source row ID.
- SODA3 requests set `includeSystem=true`, `includeSynthetic=false`, `orderingSpecifier=total`, and a bounded timeout. They use SQL LIMIT and a row-ID predicate rather than deep page offsets. The query size comes from recipe `page_size`, capped at 50,000, then shrinks if responses exceed the byte cap.

Projection expressions, aliases, aggregates, joins, GROUP/HAVING, SEARCH clauses, multi-stage queries, comments, and non-tabular assets are rejected. This is a bounded row-query parser, not a full SoQL implementation. Some reserved-word field names and unusual quoting need a later contract. Metadata is required to confirm the dataset and selected fields.

Catalog/report examples omit SELECT documents while retaining distinct operation signatures. An exported redacted GET `$query` URL is not a replayable source document: provide the original query in a private local recipe, or capture a POST template. Never reconstruct omitted filters from the catalog.

## Traversal, checkpoints, and evidence

The collector reads matching dataset metadata and `count(*)`, then requests pages with `ORDER BY :id` and `:id > last_id`. It follows the source's ID ordering; opaque Socrata IDs need not sort in the same order as Python strings. A short response does not end collection. It requires the expected row count and an empty terminal page.

Each page atomically commits records, ID/version inventory, first-page anchor, and the next cursor in SQLite. A second traversal requests just IDs and update timestamps, with its own durable cursor. Source count, selected schema/view query, and available dataset change markers are checked again. Completion requires matching inventories and counts. Duplicate/missing IDs, repeated cursors, changed versions, changed markers, and changed first-page content stop the job.

On resume, local inventory counts, record keys/IDs/versions, body hashes, and cursor consistency are checked. Completed inventories are sealed with SHA-256 hashes. Export streams all committed records to JSONL. A completed local job verifies stored data without new network requests; it does not refresh remote data.

`job.json` adds an `adapter` section with protocol, dataset ID, phase, source count, verification row count, rows with versions, inventory hashes, and source markers. `socrata-metadata.json` preserves the redacted source metadata. `coverage: "id_and_row_version_reconciled"` means observed membership and **available** row versions matched. `rows_with_version` exposes missing version evidence.

The verification pass adds roughly another traversal's request cost. Acquisition parses one bounded response at a time; inventories and records live in SQLite. `max_inventory_ids` limits the selected source count. Existing page, request, time, record, output-byte, response-byte, and transport budgets apply. Verification requests count toward request/time/byte limits; `max_pages` limits committed data pages. A budget stop can resume during either traversal.

Reconciliation is observational, not a transactional snapshot or independent source audit. Records can change after their verification request; absent timestamps leave less evidence. Stable metadata markers do not eliminate those possibilities. No million-row throughput or total-memory benchmark was performed for this adapter.

## Verification and remaining work

Tests use an independent SQLite-backed HTTP query service, server-side caps, real Chromium, an authenticated app-token fixture, subprocess termination, checkpoint damage, and an injected transaction failure. MCP checks cover discovered SODA2.1 and browser-captured SODA3 queries, including reset of captured page windows and preservation of filters/parameters. Old GET, GraphQL, and ArcGIS checkpoints still export byte-identical records with zero requests.

Binary/blob bodies, CSV export polling, legacy SODA1, write APIs, alternate custom row keys, aggregate/view transformations, token refresh, and private-account live validation remain open work. Discovery of an export URL does not prove that its body was acquired.

Contract sources: [endpoint versions](https://dev.socrata.com/docs/endpoints), [SODA3 queries](https://dev.socrata.com/docs/queries/), [paging](https://dev.socrata.com/docs/queries/page), and [system fields](https://dev.socrata.com/docs/system-fields.html).

## Scoped access and renewal

Core row collection supports scoped source bindings, exact adapter-generated read authorization and verified session repair. See [native access](NATIVE-ACCESS.md) for preparation/probe contracts, checkpoint identity and supported phases. Related/attachment pipelines retain their existing access behavior.
