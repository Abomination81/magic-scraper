# Automatic acquisition workflows

V3's `acquire-site` command connects resource discovery, observed GET/captured read collection, configured browser work, original file downloads, PDF/Parquet extraction, asynchronous exports and link feedback. The matching MCP tool is `acquire_discovered_resources(request, output_dir)`.

```sh
.venv/bin/magic-scraper acquire-site --spec examples/acquisition-resumable.json --out runs/quote-acquisition
```

Repeat the same command to resume. Exit code 0 means the supported workflow jobs exhausted their work; 2 means partial work or a run limit; 3 means invalid input or a checkpoint error. The example includes a previously observed public API seed. For another site, change `discovery.url` and remove or replace that seed. Concrete GET APIs found in HTML, scripts and acquired resources are scheduled automatically.

## What runs automatically

1. The durable frontier maps scoped resources, preserves referring sources and evaluates evidence-backed broken-link replacements.
2. Observed GET record collections compile into durable API jobs. Distinct filter values remain distinct; recognized page/offset positions normalize to one collection job. Unobserved routes and application-state objects are not promoted to verified record collections.
3. Download resources become independent, immutable one-file manifests. A later file can join the workflow without altering or restarting earlier transfers.
4. Completed files identified as PDF or Parquet enter the existing extractors. Other formats remain downloaded originals and appear in `issues.jsonl` as preserved without automatic extraction.
5. Recognized HTTP 202 status handoffs and Hugging Face Parquet conversion manifests become durable export jobs. Their result files enter the same download/extraction chain. Explicit known recipes may be supplied under `exports`; see [export contracts](EXPORTS.md).
6. Actual PDF hyperlinks and explicit HTTP URL values in API/Parquet rows become new frontier resources. Every source record/page position survives even when many references point at one URL.
7. With `tableau` enabled, observed published views enter a durable, independently verified native inventory. Selected worksheets/tables become reader jobs with preserved source, selection and credential lineage. See [automatic Tableau acquisition](TABLEAU-ACQUISITION.md).

Configure `browser_jobs` to explore explicit browser seeds and `capture_imports` to ingest immutable captured POST/GraphQL observations. Their supported read collections join the same workflow; different filters retain distinct jobs. See [capture contracts](CAPTURES.md). Optional `arcgis` policy schedules declared native relationships and selected-feature attachments; webhook subscriptions remain separate work. Saved browser discovery reports can be supplied through `discovery.imports`; the workflow revalidates concrete GET resources from that evidence. Redacted GET URLs in those reports require their original private URLs. Captured POST imports recover original URLs from their verified private templates.

## Automatically acquire linked Hub repositories — a27

Add `"hub": {}` to a new acquisition request to recognize Hugging Face repository links in the scoped frontier. Links can come from HTML, browser-report imports, records or PDF hyperlinks. No repository job or file manifest needs to be supplied. Existing workflows without `hub` retain their previous serialization and behavior.

```sh
.venv/bin/magic-scraper acquire-site --spec examples/acquisition-hub-mnist.json --out runs/mnist-pipeline
```

Repeat to resume. This public example discovers the repository from its URL, acquires the README and test Parquet file, and extracts 2,000 rows per invocation until all 10,000 rows and original images are retained. `jobs.jsonl` lists the discovery, Hub and extraction jobs and their artifacts.

`hub.origins` defaults to `["https://huggingface.co"]`; compatible origins can be supplied explicitly. Recognition does **not** grant network access: the host must also belong to discovery's URL, seeds or allowed hosts. `hub.repo_types` selects dataset/model/Space repositories. Namespace/name roots, tree views and blob/resolve/raw file links identify a repository and requested revision. Encoded branch names and `refs/pr/N` and `refs/convert/parquet` forms are retained. Single-segment names, ambiguous routes, unrelated hosts and arbitrary queries stay ordinary resources. Repository scripts and Spaces applications are never executed by this adapter.

**A file or subtree link selects its repository; `hub.include`/`exclude` then select files across that repository.** Defaults select all advertised files; set patterns to limit collection, especially for model repositories. Root, tree and file links with the same repository/revision share one job and preserve every referring resource. Different requested revisions remain separate contracts, even when they currently resolve to the same commit. Source validation and content hashes remain the [Hub collector's contract](HUB.md).

The frontier hands recognized repositories to the collector before fetching their UI or downloading unpinned file URLs. The collector pins a commit, verifies its inventory and files, and passes the completed queue directly to one extractor per format. Mixed repositories can produce both PDF and Parquet jobs without extracting the whole queue once per file. Other formats remain preserved originals with issue entries. Sparse or low-confidence PDF pages retain the existing review state; processing a page is not a claim of OCR accuracy.

`native-files.jsonl` joins repository job, commit, original path, file task ID, payload hash and payload location. Extraction rows/pages retain that file task ID; binary references retain content hashes and offsets. Acquisition associations connect the repository job to each observed URL and its frontier evidence. Inventory, file catalogs and source-hash verification are snapshotted; payloads are pinned and verified on resume.

Downloads use `downloads` options and the remaining workflow request/response-byte/time allowance. `hub` adds inventory/page bounds; extraction retains `documents` and `parquet` bounds. Renewal requests and bytes count toward the same invocation. `hub.session_repairs` accepts declared preparation workflows; only the unique matching revision-read probe is selected. Its profile and full host policy must match discovery's shared scope. Scoped credentials, signed CDN refresh and anonymous delivery retain the a26 contracts. An expired profile after discovery can renew in its pending native job; an expired profile needed for initial discovery requires preparation first. Private child `report.json` and `hub-session-repair.json` contain renewal receipts; aggregate report redaction remains unchanged.

Changing recognition/selection policy requires a new workflow directory; raising run ceilings does not. Completed reuse verifies saved evidence and sends zero requests. Parallel/Xet transfer and external files referenced only by repository scripts remain further work. Native Tableau orchestration is available in a33 through its separate `tableau` policy.

## Checkpoints and artifacts

`acquisition.sqlite3` stores sealed job, input, artifact, handoff, delivery and association entries. A single writer holds `acquisition.lock`. Each child result commits with its downstream jobs/handoffs, so a crash after a successful child can reuse that child's durable output instead of repeating the transfer.

`snapshots/` contains private, content-addressed copies of the reports and data passed between stages. Source hashes are verified while copying. Completed binary payloads/packs are pinned and rehashed in place. Every resume verifies the workflow entry inventory, snapshots and pinned payloads before scheduling new work. Completed reuse verifies local evidence; it does not check remote freshness. It does not revalidate every completed child's mutable database when the immutable result snapshots and pinned payloads already suffice.

External import files are snapshotted on their first use. Changing the original file afterward does not update that input. Append a new import path to introduce a later version. This permits an upstream browser report to evolve without invalidating evidence already delivered to the workflow. Content-addressed files left by a rolled-back handoff are removed on resume only from the workflow-owned snapshot directory.

Main outputs:

| Artifact | Contents |
|---|---|
| `acquisition-report.json` | Run budgets, job counts, remaining handoffs, limitations and output paths |
| `jobs.jsonl` | Every job, child result and immutable output receipt |
| `associations.jsonl` | Job-to-resource/operation/file references |
| `handoffs.jsonl` | Immutable resource manifests and delivery state |
| `inputs.jsonl` | Original import paths and the snapshots actually used |
| `issues.jsonl` | Files retained without extraction, invalid links and recipes requiring review |
| `discovery/site-graph.json` / `site-map.html` | Complete graph JSON and bounded map preview |
| `discovery/associations.jsonl` / `recoveries.jsonl` | Every referring source and current recovery decisions |
| `jobs/<id>/` | Existing collector, transfer or extraction checkpoints and outputs |

Public JSON/JSONL reports redact sensitive query values. The checkpoint, snapshots, manifests and datasets can contain original replay values and acquired data; they are private plaintext files, not an encrypted vault.

## Policy and limits

Set scope, profile, robots policy and private-network access under `discovery`. Contradictory grants under `harvest`, `downloads`, `export_options` or `browser_jobs` are rejected. Access challenges and Retry-After state carry between stages; a newly scheduled file/API job cannot immediately evade an origin's recorded block by using another child tool. `retry_failed` is an explicit repair retry and preserves outstanding cooldown deadlines.

A24 adds `harvest.session_repair`: browser preparation plus independent HTTP probes for selected generic API operations. Matching jobs can repair an expired session and resume within remaining workflow budgets. Other operations retain their gates; cooldowns remain binding. Recipes/captures can carry opaque `access_binding` references, with values held only in private profiles. Existing checkpoints remain reusable. See [session contracts](SESSIONS.md) for migration, receipt locations and native-adapter limits.

`max_stages_per_run`, `max_requests`, `max_total_bytes` and `max_seconds` bound one workflow invocation. A partial child runs at most once per invocation, except that new link handoffs can trigger additional discovery passes. Child-specific ceilings remain under `discovery`, `harvest`, `downloads`, `export_options`, `browser_jobs`, `documents` and `parquet`; global remaining budgets reduce their network/time allowances. HTTP byte accounting covers observed response bodies, not all wire traffic, and an engine chunk can cross a stop threshold. Synchronous extraction, hashing and validation have their own bounds and can extend beyond the cooperative workflow deadline.

`max_jobs`, `max_checkpoint_bytes`, `max_record_bytes`, `max_snapshot_bytes`, `max_snapshot_total_bytes`, `max_line_bytes` and `max_links_per_stage` bound persisted jobs, encoded metadata and handoffs. These are not RSS or total filesystem-size ceilings: SQLite/WAL/indexes, mutable child outputs, derived exports and temporary copies add overhead. A capacity stop rolls back its workflow handoff; raise the reported limit and resume. Already completed child results are reusable.

Run ceilings and appended resource/import inputs may change. Scope, capture policy, access identity and extraction behavior bind a generation; use a new output directory to change them. Depth may increase. Links imported from records/documents start new depth-zero frontier entries; `max_resources` and workflow limits still bound the resulting feedback graph.

PDF OCR/table quality remains the existing document engine's contract. A page marked for review keeps its links usable while the PDF job remains partial. Model paths and native engines must be installed separately when selected. See [document extraction](DOCUMENTS.md), [Parquet extraction](PARQUET.md), [collection contracts](COLLECTION.md) and [resource frontier](RESOURCE-FRONTIER.md).

`pipeline_exhausted` means all scheduled supported jobs completed and all handoffs were consumed. It does not mean every website path, hidden browser state, source record or file format was acquired. Read each child result's coverage and consistency fields; `whole_site_complete` remains false.

## ArcGIS attachments and relationships — a29

Add `"arcgis": {}` to a new workflow to schedule associated jobs from completed, reconciled ArcGIS collections and observed layer metadata. Attachments enter one durable queue and one extractor per format; declared relationships form a verified graph within the requested depth. Profile scope, remaining budgets and source/file/row lineage carry through these jobs. See [contracts, renewal and limits](ASSOCIATED-RESOURCES.md) and `examples/acquisition-arcgis-associated.json`.

A30 adds `arcgis.related_attachments: true` for a new workflow. Completed graphs then schedule attachment queues for verified related layers, followed by supported file extractors. `native-files.jsonl` includes the complete edge-association artifact for each graph-derived file; extraction file IDs join to it. The runnable public example is `examples/acquisition-arcgis-graph-attachments.json`. Existing workflows keep their default identity.

A31 adds `arcgis.inventory_strategy`: `per_feature` (unchanged default), `auto` (bulk only with declared capabilities), or `bulk` (required capability support). Both root and graph-node queues support it. The workflow snapshots sanitized inventory evidence and adds its `inventory_artifact` reference to acquired native files. See [bulk inventories](BULK-ATTACHMENTS.md).

## Archive members and reusable request specs (a38)

Enable `archive` to unpack verified ZIP downloads and route selected members into the existing file readers. `nested_depth` defaults to 1; original member bytes and lineage remain available even when no reader is configured. Absolute PDF links and spreadsheet cell URLs can return to discovery. See [ARCHIVES.md](ARCHIVES.md) and `examples/acquisition-archive-huggingface.json`.

`prepare-acquisition --spec FILE --out FILE` saves a compact runnable spec without network calls. `AcquisitionRequest.runnable_spec()` provides the same serializer in Python. Numeric default normalization allows proven equivalent legacy requests to reuse checkpoints while rejecting changed scope and profile identity.

## Acquired JSON Lines and member references (a39)

Enable `jsonlines: {}` in a new workflow to extract observed `.jsonl`/`.ndjson` exports or recognized line-delimited MIME types. This works for HTTP files, pinned Hub files, native browser/generated exports and selected archive members. Explicit `jsonlines.include` patterns also declare unusually named files such as X-Stream's `eval_relative.json`; this is an explicit format choice, not automatic JSON-array detection. Raising ceilings resumes the same contract.

Rows retain original physical line bytes as UTF-8 text, byte positions, hashes and exact numeric tokens. Parsed HTTP values can feed the scoped resource frontier. Archive-manifest references resolve only against acquired member catalogs. `file-links.jsonl` contains those associations, including unresolved references, manifest row provenance, target hashes and an existing enabled reader job where available. References preserve reader include/exclude selection and do not create thousands of duplicate jobs. Child readers still wait for selected archive members to complete.

See [JSONLINES.md](JSONLINES.md), `examples/jsonlines-files.json` and `examples/acquisition-jsonlines-huggingface.json`. This does not discover arbitrary files from the local filesystem or fetch media paths mentioned in a standalone manifest.

## Native HTTP download recovery (a40)

In a new browser job, set `capture_browser_files: true` and `native_downloads: {}`. Optional `native_downloads.max_wait_seconds` permits bounded waiting inside a run; the default returns a resumable partial result. Responses, download events and retry histories are checkpointed and captured as immutable acquisition artifacts. Raising nested `max_*` ceilings preserves the browser child identity. Existing jobs without the option retain their old identities; a44 content inspection applies independently to all new browser captures. See [NATIVE-DOWNLOADS.md](NATIVE-DOWNLOADS.md) for status handling, correlation limits and explicit repair.

## Compressed gzip exports

Enable `archive.gzip` in a new workflow to route observed gzip files through complete decompression verification before automatic JSONL/CSV and other reader handoffs. See [gzip policy, naming and limits](GZIP.md) and the [pinned Hub example](../examples/acquisition-gzip-huggingface.json). Existing ZIP-only policies and generations remain compatible.

## TAR containers and compressed datasets

Enable `archive.tar` to inventory and extract verified TAR downloads. Combine `gzip: {}`, `tar: {}` and `nested_depth: 2` for gzip → TAR → configured readers. Full framing and tail verification precede accepted member output. See [TAR selection, metadata and resume](TAR.md) and the [small pinned Hub example](../examples/acquisition-tar-huggingface.json). Unconfigured JSON documents and media stay available as original files.

## Ordinary JSON documents and arrays

Enable `jsondocuments` with `mode: "document"` or `mode: "array_items"` and a declared `array_pointer`. HTTP, Hub, browser and archive files use the same faithful reader. Whole-document validation precedes record-link handoff. See [JSON document usage](JSON-DOCUMENTS.md) and `examples/acquisition-json-documents-huggingface.json`.

## Browser capture eligibility (a44)

Every newly captured payload receives a bound content inspection. Quarantined login/challenge responses stay in the evidence store and never become extraction jobs after later recovery. Eligible immutable siblings can run before the browser parent completes. Old source identities remain readable and their original bytes are screened without rewriting sealed metadata. See [content validation and scoped file probes](BROWSER-CONTENT.md) for explicit renewal, detector limits and resume semantics.


## Automatic browser-export renewal (a45)

An optional browser-job `session_repair` now performs verified same-profile renewal and targeted replay. See [the contract, limits and example](BROWSER-RENEWAL.md). Older manual preparation/retry instructions remain valid. API `harvest.session_repair` does not configure browser jobs.
