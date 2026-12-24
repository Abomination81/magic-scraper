# Resumable collection batches — 3.0.0a10

Batches turn explicit API recipes or inspected Tableau choices into durable child jobs. Each child retains its acquisition and verification contract. The parent exports every row from completed children with partition provenance and measures overlap. It never silently deduplicates records or treats a business name as an independent ID.

## Inspect choices and compile a manifest

```sh
magic-scraper inspect-tableau \
  'https://tableau-ext.mt.gov/t/DOA/views/FindAnEmployerW3P/FindAnEmployer' \
  --max-domain-values 60000 --max-response-bytes 20000000 \
  --out runs/montana-map
magic-scraper plan-tableau \
  --inventory runs/montana-map/report.json \
  --recipe examples/montana-employers.recipe.json \
  --axes examples/montana-counties.axes.json \
  --out runs/montana-counties.json
magic-scraper harvest-batch runs/montana-counties.json \
  --collection-options examples/batch-collection-options.json \
  --max-partitions-per-run 5 --out runs/montana-counties
```

Repeat the last command to continue saved jobs. Increase `--max-partitions-per-run` to process more child jobs in an invocation. Completed jobs revalidate and export locally without new requests. A failed child needs `"retry_failed": true` in collection options after its problem is addressed; incomplete and access-limited work remains visible.

The compiler takes the inspector's **report.json**, which binds the inventory to its published URL. The raw `tableau-inventory.json` alone lacks that context. It selects one inspected published sheet and worksheet from the base recipe. Each axis is a finite list parameter or categorical string filter:

```json
[
  {"kind":"parameter","name":"State","values":["30"]},
  {"kind":"filter","name":"County","values":["Petroleum","Golden Valley","Wibaux"]}
]
```

Omit `values` to select every saved native choice in a complete returned domain. Explicit subsets must be present in the inspected domain. A truncated domain cannot silently become an entire axis; either inspect more values or provide an explicit subset. The manifest records observed/saved/selected counts, source truncation, domain hashes, the report hash, and observation time.

Multiple axes form a Cartesian product. The default maximum is 1,000 partitions; `--max-partitions` supports up to 10,000. Exceeding the maximum is an error, not silent truncation. Null/unsupported native choices, ambiguous worksheets, unavailable domains, invalid counts, duplicate native values, and unsupported range/hierarchical filters are rejected. Dates exposed as tagged native values can become ISO parameter inputs. Range domains are not automatically sampled.

Choices use native values. For example, the State parameter's native `"30"` maps to SDK alias `Montana`. The Tableau collector checks native readback and exact categorical selections. Changing an axis preserves other filters/parameters and the rest of the base recipe; its old `expected_count` is cleared because the new selection needs its own count.

A saved domain describes the observed context. Choices can depend on other filters or parameters, and combinations can be invalid or empty. This version does not re-inspect dependent domains after every selection. Child validation exposes mismatches. A complete batch means its selected jobs completed; it does not establish all possible combinations or all backing data.

## Other API recipes

The runner accepts any supported collection recipe, including generic GET, read-only POST/GraphQL, ArcGIS, Socrata, and Tableau. A minimal manifest is:

```json
{
  "schema_version": 1,
  "identity_paths": ["/id"],
  "partitions": [
    {"recipe":{"url":"https://your-site.example/items?region=north&offset=0&limit=200"},"selection":{"region":"north"}},
    {"recipe":{"url":"https://your-site.example/items?region=south&offset=0&limit=200"},"selection":{"region":"south"}}
  ]
}
```

Use compiled recipes or explicit pagination contracts appropriate to the source. An offset cannot be inferred merely from a `limit` argument. Duplicate recipes are rejected. A manifest is immutable for a saved batch; changing selections, identity/comparison paths, or evidence requires a new batch directory.

Collection options use the existing `HarvestOptions` fields, including host grants, robots settings, browser selection, profile name/directory, request templates, and per-child limits. Keep credentials in prepared private profiles. The batch binds the profile identity, and children independently enforce the same identity and origin grants. Repairing a profile preserves its identity; switching accounts requires a new batch.

## Budgets and recovery

| Parent option | Meaning |
|---|---|
| `--max-partitions-per-run` | Child collection attempts in this invocation; default 10. Completed local reuse does not consume an attempt. |
| `--max-requests` | Shared observed request budget; default 10,000. |
| `--max-total-bytes` | Shared counted response-body budget; default 1 GiB. |
| `--max-seconds` | Acquisition deadline; default 1,800 seconds. |
| `--max-records` | Cumulative acquired child-record bound; default 10 million. |
| `--max-output-bytes` | Cumulative child-record byte bound and separate combined-export byte bound; default 10 GiB. |

Children receive the smaller of their own limits and the remaining parent allowance. A child is attempted once per invocation; there is no uncontrolled retry loop. Known failed/blocked jobs remain in the report while other permitted work can continue. An exception that prevents trustworthy usage accounting stops subsequent network acquisition for that invocation.

Origin cooldowns and access observations persist in the parent, so a 429 does not cause an immediate switch to another partition on that origin. Profile repair or explicit `retry_failed` can clear repair gates; a future Retry-After deadline remains enforced. Individual children preserve their checkpoints and error evidence.

The parent has a single-writer file lock and SQLite state. Child recipes have stable hashes and separate directories. A process can stop between child collection and indexing: on resume, the completed child is verified locally and indexed without downloading it again. Child-index insertion and its checksum commit together. Failed imports roll back. Foreign keys, partition inventory, saved manifest/catalog, row hashes, index hashes, and child export hashes are checked. No network call occurs inside the index transaction.

Hashing, index construction, and export run locally after acquisition. These operations can exceed the acquisition time budget. Browser response accounting occurs after transfer. Physical disk use includes child databases, their exports, parent indexes, metadata, temporary exports, and the combined artifact; `max-output-bytes` is not a disk quota. A separate local HTTP benchmark verified 200,000 row occurrences (100,000 per child), using about 5.2 MiB peak traced Python heap and 87.9 MiB peak process RSS on this Mac. At 5,000 rows, the corresponding figures were 4.8 MiB and 84.6 MiB. These measurements include the fixture server and tracing overhead; they are not remote/browser throughput or million-row results.

## Output, overlap, and conflicts

Each combined JSONL line has this structure:

```json
{"_batch":{"partition":"recipe-sha256","row":1},"record":{"original":"child record"}}
```

`partition-catalog.json` maps IDs to zero-based manifest positions and selections. `batch.json` contains every child status, verification coverage, deferred reason, and artifact reference. Tool responses show at most 20 child summaries and 100 deferred entries; the file contains the full lists. Partial child records remain in their own job directories; the combined artifact includes completed children only.

The combined export is atomic and has row/byte counts and SHA-256. An export-byte limit produces a marked prefix and partial batch status. Raising the limit can regenerate the whole artifact locally. No child records are removed.

Without `identity_paths`, v3 reports distinct content fingerprints and cross-partition content overlap, leaving ID statistics unset. Default content comparison uses the full generic record, or Tableau's native `values` object so reader ordinals/display aliases do not manufacture differences. Optional `comparison_paths` select the JSON Pointer fields to compare. Missing comparison fields have explicit tagged representations.

Caller-supplied `identity_paths` add distinct-key counts, missing-key rows, IDs repeated across partitions, duplicate IDs within a partition, and IDs with conflicting content. Missing/null/blank identity values remain unkeyed. Conflicts retain every occurrence and do not choose an arbitrary winner. Caller-selected keys and identical content are evidence, not proof of unique businesses or source truth. All batches report snapshot consistency as unverified; each child's evidence remains available separately.

## MCP

`plan_tableau_collections(request, output_file)` saves a private manifest and returns its path/count. `harvest_collection_batch(manifest_file, output_dir, options)` reads that manifest and returns compact progress, overlap, and artifact metadata. There are now twelve v3 tools; the inherited v2 server remains separate.

## Remaining scope

Dependent-domain refresh, automatic partition strategies for other platforms, adaptive repartitioning after source caps, cross-partition snapshot contracts, concurrent/distributed workers, historical refresh scheduling, and automatic conflict resolution remain further work. The broader roadmap also includes operation-specific token refresh, encrypted profiles, UI/API parity, durable exploration, measured access providers, Automa demonstrations, and document/visual/media acquisition.
