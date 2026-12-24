# Shared resource discovery — a20

`crawl-resources` connects linked pages, scripts, API candidates, saved discovery reports, PDF hyperlinks and related-record URL fields into one durable queue. Each resource's outcome, graph/API evidence and newly discovered children commit together. Repeat a command to resume; a killed process leaves its uncommitted resource pending.

```sh
.venv/bin/magic-scraper crawl-resources \
  --spec examples/frontier-resumable.json --out runs/quotes-frontier
```

MCP exposes `discover_resource_frontier(request: FrontierRequest, output_dir: str)`. This is the 23rd dedicated V3 tool. Existing `discover_site`, `explore_site`, collection and extraction tools retain their interfaces. V2 remains separate.

## Add sources

The required `url` and optional `seed_urls` establish initial hosts. Additional exact hosts belong in `allowed_hosts`. Imported URLs do not expand scope automatically. Existing profile origin grants also apply.

An optional `resources` list supplies URLs, titles or required recovery fields:

```json
{
  "url": "https://publisher.example/catalog",
  "resources": [
    {
      "url": "https://publisher.example/old-report",
      "title": "Annual Population",
      "required_fields": ["population"]
    }
  ],
  "imports": [
    {"kind": "discovery", "path": "/absolute/path/browser/report.json"},
    {"kind": "pdf_links", "path": "/absolute/path/documents/links.jsonl"},
    {"kind": "related_records", "path": "/absolute/path/relationships/records.jsonl"},
    {"kind": "resources", "path": "/absolute/path/additional-resources.jsonl"}
  ]
}
```

Import formats:

| Kind | What enters the queue |
|---|---|
| `discovery` | Supported page/frame/data/script/sitemap/download nodes from a V3 report, including browser reports. API nodes require a matching concrete GET operation; POST/write/unresolved operations are not replayed. |
| `pdf_links` | HTTP(S) URI annotations from `extract_pdf_documents` / `extract-documents`. File, page, link index and geometry remain in the association. Internal document links and unsupported URI schemes are not HTTP resources. `base_url` can resolve relative URI links. |
| `related_records` | Explicit HTTP(S) string values under each record, including nested attribute fields. The relation identity, JSON Pointer and source line are retained. URLs are not guessed from prose. |
| `resources` | One `ResourceItem` JSON object per line, with `url`, optional `kind`, `document_url`, `title`, `required_fields` and `provenance`. |

Each import is pinned by SHA-256. Reusing its path with different contents fails before network work; append a new immutable path for new evidence. Already imported rows remain a snapshot in SQLite even if the import is omitted from a later request. Public reports containing redacted URLs cannot restore the original private URL and are rejected for replay. Use a private resource manifest when necessary.

New imports and resources can be appended within the existing scope. They do not erase earlier work. The same URL found on two PDF pages creates two source associations and one matching crawl task. Identity includes URL, kind and script document context; different interpretations or script bases intentionally remain separate. Query order, duplicate parameters and fragments are retained.

## Discovery and recovery

Each task runs the existing bounded static parser once. It inventories links, frames, forms, scripts/source maps, sitemap entries, declared interfaces and observed JSON APIs. Newly found work goes to SQLite instead of an in-memory drain. Script requests resolve against the document that loaded the script. API probes become tasks too, so request budgets cannot silently discard them.

This stage does not execute a browser. Use `explore_site` for menus, tabs, choices and scrolling, then import its report. POST/GraphQL acquisition continues through the existing captured request and recipe tools. WebSocket/SSE/webhook declarations remain evidence; this queue does not subscribe or create webhook deliveries.

With `recover_links: true`, broken or soft-404 resources are compared to observed replacements using the existing stable platform identity rules, or a unique supplied/anchor-derived title. An accepted candidate must be usable, have a verified publisher relationship and satisfy requested populated fields. Publisher evidence is a matching publisher domain or an actual discovery path from a shared explicit seed. Off-publisher redirects need that shared path too.

Recovery joins the candidate's observed embedding, redirect, script and API chain, including data fetched by separate queue tasks. It does not borrow fields from unrelated links. This evidence walk is bounded to 1,000 nodes and candidate selection to 30 resources; exceeded bounds remain unresolved. Populated fields are sample evidence, not complete-source verification. Multiple accepted destinations remain ambiguous. New evidence can make a prior decision ambiguous; the latest recovery result and graph decision are updated.

This automatic repair uses observed resources. Search-assisted migration recovery remains available through `resolve_resource`; its saved report can feed discovery. An unknown path with no stable identity or usable title remains unresolved rather than being replaced by a guessed URL.

## Resume and bounds

The directory is locked to one writer. SQLite commits outcomes and children in the same transaction; requests can repeat after interruption, but committed successful work is reused. Per-entry SHA-256 hashes, byte counts, an incremental inventory checksum and structural/index checks detect corrupt or incomplete checkpoints before network work. These are integrity checks, not cryptographic authentication against an attacker who can rewrite the whole database.

Defaults include 100,000 stored resources, 100 resources attempted per run, 300 seconds for the network loop, 1 GiB encoded checkpoint payload, 20 MB per entry, 1 GiB per import and 2 MB per JSONL line. Inherited request/response/total-byte and parser limits also apply. Resource traversal uses `max_resources_per_run`; inherited `max_pages` and `max_assets` are not its run-wide quotas.

Execution/storage limits and `max_depth` may increase on resume. Depth-bound resources then become eligible. A newly found shorter path can re-expand a previously observed resource to propagate the greater remaining depth. Scope, response/parser settings and profile identity bind the generation; change them in a new output directory.

Transient network/server/rate failures have bounded attempt cycles and persisted retry times. `Retry-After` survives a restart and explicit retry. Blocked access and exhausted failures remain visible. After repairing access, set `retry_failed: true` to start a new bounded attempt cycle; this preserves cooldown deadlines. The queue does not wait indefinitely for future retry times and does not solve an interactive challenge automatically.

Resource/record/checkpoint capacity exhaustion during processing rolls back that resource's outcome and children, leaving its prior pending state. Increase the relevant bound and resume. Invalid imports or insufficient capacity during initialization fail without committing a partial import. A recovery/export failure can occur after resource commits; repeating the request reuses those commits.

The encoded checkpoint limit excludes SQLite/WAL/index overhead and derived exports. Response/parser bounds limit one resource at a time; this is not a hard RSS or wire-byte ceiling. Validation, import hashing, recovery and export are separate from the network-loop timeout, and native operations are not preempted mid-call. Some key lists and bounded map previews are held in memory; full record/report payloads are read incrementally from SQLite.

## Artifacts and acquisition handoff

| Artifact | Meaning |
|---|---|
| `frontier.sqlite3`, `frontier.lock` | Private checkpoint and exclusive writer lock. |
| `resources.jsonl` | Every task, current state and its bounded discovery report. |
| `associations.jsonl` | Every source reference and parent relationship. |
| `recoveries.jsonl` | Current replacement decisions, candidates, identity/field/publisher evidence and reasons. |
| `imports.jsonl` | Imported source hashes and counts. |
| `api-catalog.json` | Merged operation evidence for `compile_api_recipe` and `harvest_api`. |
| `site-graph.json` | Full streamed node/edge/evidence graph. |
| `site-map.html` | Standalone preview of up to 1,000 nodes and 3,000 edges; full JSON retains the rest. |
| `downloads.private.jsonl` | Direct input to `download_file_batch`, including every referring source. |
| `frontier-report.json` | Counts, parser limits, unfinished states, run metrics and artifact receipts. |

Known file extensions and observed binary/download MIME types are handed to the file manifest. An extensionless file may require a bounded HTTP read to identify its type. This does not mean the full file has been downloaded. The manifest can feed the existing resumable downloader, then PDF or Parquet extraction. Import the resulting document links to continue the same frontier.

The checkpoint and download manifest retain exact raw URLs and replay context in plaintext, mode 0600. Public JSON/HTML outputs redact common credential values. Arbitrary business/page data is not automatically classified as secret. No existing V2 configuration or global MCP registration is modified.

`frontier_exhausted` describes observed eligible work. Depth-bound, failed, retrying, blocked or parser-limited resources keep it false. Excluded hosts and queued file transfers are accounted for separately. Even an exhausted resource queue reports `whole_site_complete: false` and `record_completeness: not_evaluated`. Completed reuse is a local snapshot check, not remote freshness verification. Pure exports are deterministic on unchanged reuse; the report's current-run metrics can change.

CLI exit 0 means the scoped resource frontier is exhausted, 2 means partial work, and 3 covers invalid input/checkpoints/locks. Complete record and file acquisition must be verified through the corresponding collection/download tools.

## Native repository handoffs — a27

Optional `hub_origins` recognizes scoped Hub repository/tree/file URLs and emits `hub` tasks without fetching their UI or unpinned payload. This is a discovery handoff, not file acquisition. The [acquisition workflow](ACQUISITION.md) supplies matching recognition policy and executes native jobs. An origin in this list does not expand allowed network scope. With no origins configured, existing frontier serialization and behavior remain unchanged.
