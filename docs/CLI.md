# Command-line guide

Run these examples from the project root with your [environment activated](../README.md#try-it-offline). Use `magic-scraper --help` to list commands and `magic-scraper scrape --help` for page options. Commands with public URLs make live requests. Adapt placeholder hosts and selectors before use.

## Extract and check records

```sh
magic-scraper scrape https://quotes.toscrape.com/ \
  --render off --max-pages 2 --row '.quote' \
  --field 'quote=.text' --field 'author=.author' \
  --field 'profile=a::attr(href)' --next-selector 'li.next a' \
  --key-field quote --required author --required profile --out runs/quotes
```

- `--row` scopes the field selectors to one record. Omit it for a single record per page. Use `--want` for a projection such as `--want price` or a JSON Pointer.
- `--key-field` selects the identity used to detect repeats. Use `--expected-total` when the source supplies a reliable count. `--strict` holds unresolved records in `review_records` and skips export.
- Each export creates one timestamped folder inside `--out`. Use `exported.export_dir` for the folder or `exported.json_path` and `exported.csv_path` for the files. The saved run used by `read` lives separately in [local storage](../SECURITY.md#local-data).
- Use [the CSV column naming rules](KEYCHAIN.md#export-saved-results) to distinguish nested fields from names containing dots. JSON retains the original structure.
- `--since-run RUN_ID` compares against an earlier run. A partial crawl cannot establish that missing rows were deleted.

## Browser rendering

Install Chromium in the same environment as the command.

```sh
python -m pip install '.[browser-capture]'
python -m playwright install chromium
```

`scrape` defaults to `--render auto`. Use `--render off` for HTTP only and `--render always` to request the document in Chromium. Site rules and scope checks still apply before navigation. A resource on a separate host needs its own `--allow-host` entry. See [browser sessions](SESSIONS.md) for authorized sign-in and [MCP access behavior](KEYCHAIN.md#access-and-coverage) for interactive and provider settings.

## Inspect a stopped run

Use the `run_id` from a saved result. These commands read local state.

```sh
magic-scraper read RUN_ID
magic-scraper read RUN_ID --section records --offset 0 --limit 10 --verify-full
magic-scraper read RUN_ID --section pages
```

For a failed request that returns no rows, add `--save-failure` to `scrape`. When a diagnostic trace is available, read the returned `failure_run_id` separately.

```sh
magic-scraper read FAILURE_RUN_ID --section acquisition_failure --verify-full
```

Check the failed stage before interpreting an HTTP status. A `site_rules` refusal can stop the run before any request to the product page. A `document` trace shows responses from the attempted navigation. The failure receipt omits the page body.

For `scrape`, exit code 0 means the command returned `ok`. Exit code 2 also covers incomplete and failed reads. Invalid arguments from the parser exit with 2. Validation and file errors handled by the CLI exit with 3. Inspect the JSON status and warnings before consuming an export. See [product review](PRODUCTS.md) for saved-page replay and offer checks.

## Run the installed build

```sh
magic-scraper --help
magic-scraper discover https://example.com --out runs/example
magic-scraper apis https://jsonplaceholder.typicode.com --out runs/apis
```

`discover` and `apis` use the same discovery pipeline. The separate MCP API tool includes an API preview; the complete catalog is always saved to disk.

## Verify API sessions and recover interrupted collections

V3 now keeps different API credentials separate on the same host. Optional HTTP read probes verify a candidate browser session before it replaces the saved profile. A declared `session_repair` workflow can renew access and resume the same generic GET/POST/GraphQL checkpoint, with bounded attempts and shared budgets. See [session setup and runnable public examples](SESSIONS.md). Old profiles remain readable in explicit legacy mode; newly prepared profiles default to scoped headers.

## Acquire discovered resources automatically

```sh
magic-scraper acquire-site --spec examples/acquisition-resumable.json --out runs/quote-acquisition
```

The workflow maps resources, collects observed GET APIs, downloads files, extracts configured PDF/Parquet/CSV/spreadsheet/JSONL data and feeds record/document links back into discovery. It preserves each source reference and resumes immutable handoffs between stages. The matching MCP tool is `acquire_discovered_resources`. [Acquisition usage](ACQUISITION.md) explains scope, partial results, snapshots and limits. The example includes a previously observed public API seed.

## Collect browser-selected API variants

```sh
magic-scraper acquire-site --spec examples/acquisition-browser.json --out runs/browser-acquisition
```

Configured browser jobs now hand observed GET resources and concrete POST/GraphQL captures to automatic collection. Different filters retain different jobs; recognized pagination positions share one job. `api-captures.jsonl` preserves request references and originating actions across browser resumes. `compile-capture` / `compile_captured_api` select one exact request when an aggregate catalog operation is ambiguous. [Capture and browser-workflow usage](CAPTURES.md) covers private templates, imports, read contracts and limits.

## Resume background export jobs

```sh
magic-scraper harvest-export --spec examples/export-huggingface.json --out runs/demo-conversion
magic-scraper acquire-site --spec examples/acquisition-huggingface-export.json --out runs/demo-workflow
```

The collector persists submission intent, status polling, retry deadlines and result manifests. Known read-export POSTs use private templates; uncertain submissions require the existing status URL or a service-supported idempotency key. Recognized HTTP 202 and Hugging Face conversion endpoints feed automatic download/extraction jobs. Partial conversion remains partial. [Export usage](EXPORTS.md) covers generic contracts, pinned converted files and recovery.

## Resume discovery across sources

```sh
magic-scraper crawl-resources --spec examples/frontier-resumable.json --out runs/quotes-frontier
```

Repeat the command to resume. Add saved discovery reports, extracted PDF links or related-record exports through `imports` in the spec. The queue saves every source association, recovers verified moved resources, and emits API and file manifests for the existing acquisition tools. [Resource frontier usage](RESOURCE-FRONTIER.md) explains imports, contracts, limits and the acquisition handoff.

## Recover a moved resource

```sh
magic-scraper resolve \
  'https://dataportal.mt.gov/#/site/DLILMIPub/views/FindAnEmployerW3P/FindAnEmployer' \
  --catalog 'https://data.mt.gov/Datasets?category=Labor+Market+Information' \
  --title 'Find an Employer' \
  --publisher 'Montana Department of Labor and Industry' \
  --no-search --max-pages 12 --max-requests 30 \
  --max-assets 4 --browser auto --max-browser-pages 2 --timeout 8 \
  --out runs/montana
```

This route was verified live on October 31, 2026: the official catalog led to the matching `FindAnEmployerW3P/FindAnEmployer` workbook on `tableau-ext.mt.gov`.

A recovery request can add repeated `--require` arguments, such as `--require 'Contact First Name' --require 'Contact Title'`. Acceptance then requires populated fields in an accessible page, linked JSON response, or captured browser response. A column heading alone does not qualify. Case, spacing, and punctuation are normalized; semantic aliases such as “manager” meaning “owner” are not invented. The original recovery run verified the replacement URL. A9 subsequently collected **55,127 selected worksheet summary rows**, with contact-field population reported separately; underlying-table access remains denied.

Recovery preserves resource identity across Tableau fragments and paths, Socrata dataset IDs, and ArcGIS item IDs. Other resources need `--title` for title-based matching. It considers the original URL, supplied candidates, previously verified aliases, optional web-search results, and publisher links/frames/redirects. Search results on the original publisher's registered domain can establish a catalog starting point. Private public-suffix boundaries, such as separate `github.io` tenants, remain separate. `--catalog` and `--candidate-url` are explicit trusted inputs. A same-domain relationship is supporting evidence, not cryptographic proof of ownership.

Accepted aliases are stored locally and revalidated on the next run. The search provider uses DDGS and needs no key; failures are reported and do not prevent supplied catalogs from being used. Use `--no-search` for deterministic runs.

## Map a site and discover APIs

The crawler collects:

- Linked pages, SPA fragments, frames, redirects, forms and their field names, downloadable resource links, and route declarations.
- Robots and sitemap documents, including sitemap indexes.
- JavaScript imports, linked and embedded source maps, and static `fetch`, Axios, and XHR calls using a JavaScript syntax tree.
- Published OpenAPI/Swagger paths, required query arguments, declared webhooks, and static WebSocket/EventSource references.
- JSON response field shapes, populated fields, observed record counts, and pagination hints.
- Browser-observed JSON API operations, including POST and GraphQL operation distinctions, when browser capture or HAR import is used.

Static discovery starts with ordinary HTML/JSON requests. Set `--browser auto` to try the installed Obscura CLI first and use Chromium when response capture or fuller browser support is needed. `--browser chromium` directly selects network capture. Rendering is optional; the default is `off`. Browser contexts are fresh and do not reuse the user's logged-in Chrome profile.

For interaction-triggered APIs, provide explicit actions:

```sh
magic-scraper apis https://your-site.example/search \
  --browser chromium --actions examples/search-actions.json \
  --allow-host api.your-site.example --out runs/interactive
```

Edit the example selectors for the target. Supported actions are `click`, `fill`, `select`, `press`, `wait_for`, and `scroll`. In `discover`/`apis`, they run only on the initial URL. Use `explore` below for automatic bounded interaction. The Obscura CLI adapter does not support actions; use `auto` or `chromium` for them.

An existing network recording can also provide observations:

```sh
magic-scraper apis https://your-site.example \
  --har /absolute/path/session.har --out runs/imported
```

HAR imports are bounded to 50 MB and 2,000 entries. Reports retain structural evidence and hashes, not raw response bodies or authentication headers. Common credential query/body fields are redacted; GraphQL and SoQL SELECT documents are omitted from exported request examples while their operation signatures remain distinct. Treat recordings and arbitrary request examples as potentially sensitive local files.

## Explore menus, filters, and interaction-triggered APIs

```sh
magic-scraper explore https://your-site.example/catalog \
  --max-states 30 --max-actions 100 --max-seconds 120 \
  --allow-host api.your-site.example --out runs/exploration
```

`explore` inventories hidden and visible controls, opens menus/details, follows tabs and links, selects available options, and scrolls actual containers. It covers scoped frames and open shadow roots. Dependent options are re-inventoried after each state change. Each branch replays its path in a fresh browser context and checks the expected parent state before continuing.

For text searches, provide candidate values with `--form-values examples/explore-values.json` after adapting the selectors and values. `--actions` supplies explicit bootstrap steps that replay before each branch. `--click-selector` adds an intended control whose role/name does not identify it as a data-navigation action. Network policy still blocks unconfigured writes; `--allow-read-post` explicitly enables an exact read-only POST endpoint. GraphQL query requests are distinguished conservatively from mutations.

The default `--browser auto` tries an Obscura CDP capability probe for interception, layout, scrolling, visibility, and frames, then selects Chromium when the probe cannot pass. The report records the actual outcome. A forced `--browser obscura` does not silently switch engines.

Outputs add `ui-report.json`, `ui-controls.json`, `dom-items.jsonl`, and individual state files. The site graph includes UI states, controls, actions, and action-to-API relationships. GET operations and supported captured read-only POST operations enter the `compile-api` → `harvest` path below. Successful record-bearing POST captures save a private request template; public artifacts contain its content hash reference.

Exploration returns **partial** with explicit coverage and deferred work, including unvisited branches and input values it could not infer. It does not claim every UI state or record was discovered. Named profiles now supply session continuity; UI paths now resume from `ui.sqlite3`. Repeat the same command and output directory; `--max-branches-per-run` controls each run. `ui_frontier_status: exhausted` describes the selected eligible queue, while whole-site completeness remains false. Closed shadow roots and canvas interpretation remain future work. [EXPLORATION.md](EXPLORATION.md) describes the controls, policies, budgets, and evidence contract.

## Prepare a reusable session

```sh
magic-scraper prepare-session https://your-site.example/catalog \
  --profile catalog --headed --ready-selector '#results' --max-seconds 300
magic-scraper explore https://your-site.example/catalog \
  --profile catalog --out runs/signed-in-discovery
magic-scraper harvest --recipe runs/recipe.json \
  --profile catalog --out runs/signed-in-dataset
magic-scraper inspect-session catalog
```

Adapt the ready selector to the intended signed-in page. Complete login in the visible browser; credentials are not passed in chat or action JSON. Omit `--headed` for automatic guest/bootstrap flows. Repeating preparation with the same profile repairs its state while retaining its local identity. Failed preparation preserves the previous saved file.

Profiles restore cookies, local storage, IndexedDB, and a scoped session-storage snapshot. Observed authorization, app-token, and CSRF headers support HTTP collection, and cookie rotations persist across invocations. Exact origin grants, single-writer leases, expiry checks on opening, and job/profile identity checks constrain reuse. An access failure preserves the committed collection cursor; repair the profile, then repeat the command.

**Profiles contain credentials in private local files (0700 directory, 0600 files on Unix); they are not encrypted.** By default, they live in `profiles/` under [local storage](../SECURITY.md#local-data). Reports and inspection return metadata only. Readiness is an observed page condition; HTTP access and data coverage are checked during collection. [SESSIONS.md](SESSIONS.md) explains the contract and remaining limits.

## Evidence and limits

| State | Meaning |
|---|---|
| `candidate` | Found in HTML, JavaScript, or an API definition; response not verified. |
| `observed` | Seen in a browser/HAR or HTTP observation. It is not an independent replay guarantee. |
| `validated` (API) | A concrete GET returned successful structured data. Pagination, other parameter values, and full dataset completeness remain unverified. |

GET probes are restricted to scoped hosts and resolved URLs; known write paths and GraphQL mutations are excluded. POST operations are captured during browser navigation or a provided workflow; the probe engine does not replay them. `--no-probe` disables additional API probes; JSON encountered during normal crawling remains an observed HTTP result.

Default limits are 30 pages, depth 3, 100 requests, 30 assets, 100 operations, 2 MB per HTTP response, 30 MB of counted response data, and 10 seconds per request. API/model inputs expose additional bounds. CLI flags include `--max-pages`, `--max-depth`, `--max-requests`, `--max-assets`, `--max-browser-pages`, `--timeout`, and `--delay`.

Scope uses exact hosts, including ports. Use repeated `--allow-host` arguments for known API/CDN hosts. The resolver can add a host reached through publisher evidence. Private addresses are rejected by default; `--allow-private` supports deliberate local development. This is a local tool, not a hardened public URL-fetching service: DNS checks are not transport-pinned, and Obscura CLI subrequests do not expose full scope/budget interception. Chromium enforces request scope and counts requests, but its byte meter covers captured JSON and DOM, not every transferred resource. Browser limitations are recorded in the run.

`robots.txt`, Retry-After, per-host delays, bounded retries, redirect checks, and a failure circuit breaker are active. Challenges, authentication requirements, soft 404s, truncation, and exhausted budgets are reported separately. Profile-backed access failures and cooldowns persist across runs. Authentication/permission gates affect the failed path; challenges and rate limits can affect the origin. No new CAPTCHA solver is enabled.

`complete` means no known unprocessed frontier/parse/capacity limitation within the configured discovery scope. It never means the whole website or dataset was collected. `partial` preserves useful results with explicit reasons; `unavailable` means no usable page/data resource was obtained. Recovery has `recovered` or `unresolved`, with separate `discovery_status`. Exit codes are 0 for complete/recovered, 2 for partial/unavailable/unresolved, and 3 for invalid input/local setup errors.

## Download large files with durable recovery

```sh
magic-scraper download \
  https://www.rfc-editor.org/rfc/rfc9110.txt \
  --out runs/rfc9110.txt \
  --sha256 21c1cdce6ab0e5509b04d84a28000836c7a087cf786efe6f04877ebfff47232a
```

`--out` is a filename for this command. File bodies stream to disk in 64 KiB chunks. The downloader creates adjacent `.part`, `.download.json`, and `.lock` files. Repeating the same command verifies the saved prefix and continues when the server supplies a usable validator and byte ranges. Otherwise it restarts safely. A completed local file is hashed before reuse; this reuse verifies local integrity, not freshness at the remote URL. Choose a new destination to obtain a new snapshot.

`--sha256` is optional and verifies an independently known checksum. Without it, the receipt reports local SHA-256 and HTTP framing checks, not independent source authenticity or dataset completeness. A successful file download does not prove that the source export contains every record.

Defaults are 10 GiB maximum file size, 10 GiB of file bytes written per invocation, 300 seconds of transfer time, 20 requests, 30 seconds per network operation, and three retries. Set `--max-bytes`, `--transfer-budget`, `--max-seconds`, `--max-requests`, `--timeout`, and `--retries` as needed. `--transfer-budget 131072` deliberately stops after 128 KiB for a recovery trial. A read can receive one additional chunk before the write budget stops it; receipt counters distinguish received and written file-body bytes. Robots metadata uses a separate small response budget. Prefix hashing and local file verification occur before the transfer deadline.

Strong ETags are preferred for `If-Range`. Date-based continuation requires no ETag and a valid Date at least 60 seconds after Last-Modified. Weak or invalid validators cause restart. Incorrect ranges, changed validators, damaged committed data, and unexpected HTML/challenge responses do not produce a completed output. Retry-After persists across invocations. Existing files without a matching manifest are not overwritten.

Scope and private-address defaults also apply here. Add known download/CDN hosts with `--allow-host`. Query credentials are redacted from receipts, but command arguments remain local shell/process input. Use `--profile` for the scoped cookie/header bridge; its origin grants must also cover any download/CDN host. Do not put reusable credentials in shared commands. Changing an expiring signed URL currently requires a new output path. The downloader requests identity content encoding and rejects a server that ignores it; the separate opt-in [archive adapter](ARCHIVES.md) handles ZIP member extraction after acquisition.

The command returns exit code 0 for complete, 2 for a reported partial/failure/limit state, and 3 for invalid input or local setup errors. It downloads direct files; use `harvest` for supported JSON API pagination. Use `harvest-export` for supported asynchronous export-job polling; see [export contracts](EXPORTS.md).

## Collect complete API responses across pages

```sh
magic-scraper harvest \
  'https://api.worldbank.org/v2/country?format=json&per_page=100' \
  --out runs/worldbank
```

This live example automatically detected the response's record array, page parameter, total count, and ID field on November 1, 2026. It collected 296 countries and aggregates across three pages. The result's count matched the source metadata; source snapshot consistency remains unverified.

To collect an operation found by `discover` or `apis`, use its ID from `api-catalog.json`:

```sh
magic-scraper compile-api runs/example/api-catalog.json \
  --operation OPERATION_ID --out runs/recipe.json
magic-scraper harvest --recipe runs/recipe.json --out runs/dataset
```

The compiler accepts concrete read-only GET operations and captured JSON POST requests. GraphQL operations are parsed and must select a query; supported SODA3 SELECT requests use the Socrata adapter; other JSON POST operations require `compile-api --read-post`. Mutation/subscription operations, unresolved URLs, missing private templates, and application-state responses are rejected. Compilation is a contract-building step; runtime collection validates the actual response and continuation.

The collector detects common offset/page query parameters, page metadata, next URLs, cursor fields, HTTP Link headers, record arrays, totals, and candidate ID fields. For other shapes, configure JSON Pointer paths and pagination explicitly. [COLLECTION.md](COLLECTION.md) documents the recipe and limits; [worldbank.recipe.json](../examples/worldbank.recipe.json) is a complete example.

For GraphQL, the collector can infer a connection's `after`/`first` variable bindings, `edges`/`nodes`, `pageInfo`, and `totalCount`. JSON POST supports body offset/page/cursor pagination while preserving fixed filters. To try the public single-response example:

```sh
magic-scraper harvest --recipe examples/countries-graphql.recipe.json \
  --out runs/countries
```

The November 1 smoke test returned 250 distinct country/territory codes. It verifies one public response, with no independent expected total or snapshot guarantee. [POST-GRAPHQL.md](POST-GRAPHQL.md) covers captured templates, explicit request bodies, pagination controls, and limits.

Private request templates live under `requests/` in the [data directory](../SECURITY.md#local-data). `--requests-dir` must be consistent across capture, compilation, and collection. Templates and collection checkpoints may contain raw body credentials. They use private local files, **not encryption**; shared catalog/report JSON omits GraphQL/SoQL documents and common credential fields.

Repeat the same command and output directory to resume. `--max-pages 2` deliberately creates a bounded first run; increasing that limit resumes its saved cursor. Records and cursors commit together in SQLite, and `records.jsonl` contains every committed record. There is no 2,000-row export limit. Required fields, stable keys, filters, totals, loops, conflicts, and the first-page resume anchor are checked. No-ID records retain identical values as separate rows; ambiguous repeated pages stop with an explicit reason.

`job.json` reports count coverage separately from snapshot consistency. `complete` means the selected recipe reached its terminal condition and matched its expected count when one was available. It does not establish that every record on the website was collected. `partial` jobs have pending work; `incomplete` means pagination ended with a count mismatch; `failed` records a contract or integrity problem. Raise a budget to resume a partial job. Use `--retry-failed` only after addressing a failed job's reported cause. Changed recipes require a new directory.

## Discover and collect ArcGIS layers

```sh
magic-scraper discover \
  'https://sampleserver6.arcgisonline.com/arcgis/rest/services/USA/MapServer' \
  --out runs/arcgis-map
magic-scraper harvest --recipe examples/arcgis-states.recipe.json \
  --out runs/arcgis-states
```

Service metadata reveals layers and tables; published item/Web Map JSON reveals referenced services. Related tables enter the map. Current FeatureServer attachment paths can now be acquired from a completed source collection; see [FILES.md](FILES.md). Existing scope and discovery budgets apply.

`harvest` automatically selects the adapter for GET `FeatureServer/ID`, `MapServer/ID`, and their `/query` URLs. It reads the source count and object-ID field, partitions oversized ID inventories, adapts capped feature batches, and compares the final ID inventory with the original. Checkpoints survive process termination. Output retains attributes and requested Esri JSON geometry; layer metadata is saved separately.

The live States example collected 51 sample records across six feature batches and reconciled their IDs. Snapshot consistency remains unverified. [ARCGIS.md](ARCGIS.md) covers filters, budgets, evidence, and unsupported interfaces. Use `--adapter generic` to opt out; an existing generic ArcGIS job must keep that mode or use a new directory for the adapter.

## Bulk files and record attachments

```sh
magic-scraper plan-downloads runs/site/report.json --out runs/files.jsonl
magic-scraper download-batch runs/files.jsonl --out runs/files
magic-scraper harvest-attachments --spec examples/arcgis-attachments.json --out runs/attachments
```

The file queue validates a frozen JSONL manifest, keeps every source association, resumes byte checkpoints, and checks local hashes/expected sizes. ArcGIS acquisition uses a completed FeatureServer source job, discovers original attachments per OID, and rechecks their metadata after download. The live sample collected 12 files / 7,576,559 bytes for three selected IDs. [FILES.md](FILES.md) covers inputs, bounds, profiles, artifacts, and coverage limits.

## Acquire a Hugging Face repository

```sh
magic-scraper harvest-hub --spec examples/hub-mnist.json --out runs/mnist
```

The command pins the requested revision to a commit, enumerates every paginated tree entry, downloads selected original files, repeats the inventory, and verifies Git/LFS source hashes. Repeat it to resume. Signed CDN delivery uses an anonymous client without source-profile credentials. The live MNIST trial acquired all four advertised files / 18,165,651 bytes. The extraction stage below decodes the two Parquet files. [HUB.md](HUB.md) covers filters, budgets, access, and evidence.

## Extract downloaded Parquet files

```sh
python -m pip install '.[parquet]'
magic-scraper extract-parquet --spec examples/parquet-mnist.json --out runs/mnist-records
```

The source is a completed file queue such as `runs/mnist/downloads`. Extraction preserves every selected row/column, its source file and row-group position, and embedded binaries in a deduplicated archive. It resumes mid-file and integrates with dataset reconciliation. Live verification recovered all 70,000 MNIST rows and 70,000 image payloads exactly. [PARQUET.md](PARQUET.md) documents types, binary access, bounds, and coverage.

## Extract downloaded PDFs

```sh
python -m pip install '.[pdf-extraction]'
magic-scraper extract-documents --spec examples/pdf-documents.json --out runs/documents
```

Edit the example to point to a completed download queue. Extraction resumes by page or attachment and preserves original files, native/OCR text, tables, forms, annotations, declared links, images and previews. Optional local Docling models add scanned-table cell geometry. Review/failed units prevent acceptance; processing completion does not guarantee recognition accuracy. [DOCUMENTS.md](DOCUMENTS.md) covers setup, bounds, binary references and reconciliation.

## Discover and collect Socrata datasets

```sh
magic-scraper discover 'https://soda.demo.socrata.com/d/4tka-6guv' \
  --out runs/socrata-map
magic-scraper harvest --recipe examples/socrata-earthquakes.recipe.json \
  --out runs/socrata-earthquakes
```

Dataset pages and metadata expose SODA2.1 GET, SODA3 POST, and a declared CSV export path. The adapter follows source row IDs from the beginning, preserves supported fields/filters, replaces captured page windows, and commits records and cursors together. A second pass reconciles IDs and available update timestamps before completion. Response caps, interrupted processes, and verification-budget stops can resume.

The public demo download stopped after 2,700 rows and resumed to **10,821 historical sample rows**, with ID/version reconciliation. Stable source markers remain observational evidence, not an atomic snapshot. SODA3 requires authentication or an app token: the guest demo request was forbidden; authenticated SODA3 is verified on the controlled browser/API fixture. Profiles now capture scoped `X-App-Token` headers. [SOCRATA.md](SOCRATA.md) gives the exact query, access, checkpoint, and evidence contract.

## Map and collect Tableau workbooks

```sh
magic-scraper inspect-tableau \
  'https://tableau-ext.mt.gov/t/DOA/views/FindAnEmployerW3P/FindAnEmployer' \
  --out runs/tableau-map
magic-scraper harvest --recipe examples/montana-employers.recipe.json \
  --out runs/montana-employers
```

Inspection maps published sheets, worksheets, accessible logical tables, categorical filter domains, and parameter choices. Its catalog compiles into summary, underlying, or data-source reader recipes. Profiles provide session continuity. The adapter uses the target server's supported Embedding API through the capability-selected browser.

Reader pages commit atomically, resume after prefix verification, and undergo a second-reader comparison. Original captions, native/display values, nulls, aliases, and reader positions remain explicit. A separate field profile reports populated/null/empty counts and aggregation markers.

The recovered Montana view yielded **55,127 selected summary rows over 111 pages**, with matching replay. **38,017** rows had populated contact-name fields; **32,175** had a contact title. This is source data, not independently verified ownership. Underlying-table access was denied. The live inventory captured 12 filter domains and 52 State parameter choices. [TABLEAU.md](TABLEAU.md) describes selection semantics, limits, access evidence, and larger-domain controls.

## Collect across discovered filters and parameters

```sh
magic-scraper plan-tableau \
  --inventory runs/tableau-map/report.json \
  --recipe examples/montana-employers.recipe.json \
  --axes examples/montana-counties.axes.json \
  --out runs/montana-counties.json
magic-scraper harvest-batch runs/montana-counties.json \
  --collection-options examples/batch-collection-options.json \
  --max-partitions-per-run 5 --out runs/montana-counties
```

Repeat `harvest-batch` to continue. Each selected filter/parameter combination has an independent collection checkpoint and validation result. Completed children are rechecked locally; partial children resume. Shared request/byte/time limits and origin cooldowns bound acquisition across jobs. The compiler rejects truncated whole domains and oversized Cartesian products; explicit native-value subsets are supported.

The combined JSONL preserves every completed child row with its partition ID. A private catalog maps IDs to selections. Content overlap is measured automatically; optional identity/comparison pointers expose repeated IDs and conflicting values without discarding records. A complete batch means the selected jobs completed, with their individual coverage evidence; it does not prove a whole-source snapshot. Generic GET/POST/GraphQL and platform recipes can also be supplied directly in a manifest. [BATCHES.md](BATCHES.md) documents the formats, budgets, and limits.

## Discover choices that depend on earlier selections

```sh
magic-scraper walk-tableau \
  --recipe examples/montana-employers.recipe.json \
  --axes examples/montana-idaho-paths.axes.json \
  --collection-options examples/batch-collection-options.json \
  --max-contexts-per-run 2 --out runs/dependent-paths
```

Repeat to resume. The walker refreshes relevant choices at each State → County → City context, checks the entire selection path, and verifies every saved context on a second pass. A complete `manifest.json` feeds directly into `harvest-batch`. Unknown requested choices, unsupported empty domains, source changes, and exhausted budgets remain explicit. [DEPENDENT-PATHS.md](DEPENDENT-PATHS.md) describes ordering, checkpoints, verification, and limits.

## Compare a reference download with its partitions

Edit the two dataset paths in the example, then run:

```sh
magic-scraper reconcile \
  --spec examples/reconcile-datasets.json --out runs/comparison
```

The command checks managed artifact hashes and row indexes, compares exact record multiplicities, and saves full difference details. Optional identity fields reveal missing IDs, repeated groups, and changed fields. Chunked indexing resumes after interruption; changed inputs require a new comparison directory. `accepted` records whether the configured comparison passed; `complete` alone means the comparison finished. Raw JSONL requires an explicit artifact-only completion policy. [RECONCILIATION.md](RECONCILIATION.md) covers projections, evidence, budgets, and acceptance.

## Choose partitions automatically

```sh
magic-scraper harvest-adaptive \
  --spec examples/adaptive-petroleum.json --out runs/adaptive
```

The planner preserves the example's State/County selection, considers remaining categorical filters, and splits selections above the preferred row count. It verifies each context, collects all leaves with shared budgets, and checks parent/child totals and planned leaf metadata. An optional reference supplies exact record comparison. Unsplittable or depth-limited leaves remain visible and can still be collected in full. [ADAPTIVE.md](ADAPTIVE.md) covers selection, null values, recovery, costs, and limits.

## Saved artifacts and state

Each discovery/recovery run writes:

- `report.json`: full result, observations, evidence, coverage, and metrics.
- `site-graph.json`: nodes, relationships, and evidence references.
- `site-map.html`: standalone searchable resource map with type/state filters and evidence details.
- `api-catalog.json`: complete operation catalog, without the MCP preview limit.
- `coverage-report.json`: limits, skipped work, warnings, and counters.
- `recovery-decision.json`: recovery candidates, reasons, and selected URL, when applicable.

The map displays up to 1,000 matches at a time. The JSON retains the full bounded graph. Outputs are written atomically. See [local storage](../SECURITY.md#local-data) for the defaults. Use `--state-dir` and `--out` to choose different locations.

## Follow related API records

After collecting an ArcGIS layer/table, run `harvest-related` with [examples/arcgis-relationships.json](../examples/arcgis-relationships.json). It follows declared relationships, keeps every directed association, deduplicates nodes, handles cycles and response caps, and resumes SQLite ranges/frontier after interruption. Native counts (where supported), a second record/membership pass and metadata checks determine acceptance. Depth boundaries and legacy count limitations remain explicit. [RELATIONSHIPS.md](RELATIONSHIPS.md) explains coverage, artifacts and managed reconciliation.

## Automatic access discovery

`magic-scraper discover-access URL --out runs/access-map` discovers read paths and verifies their field contracts in fresh browser contexts. It saves metadata and reusable action/SDK recipes, without exporting entity records. Tableau worksheets, datasource fields, underlying/logical readers, filter domains and VDS metadata capabilities are discovered dynamically. Ordinary pages use bounded read-control exploration with REST/GraphQL request attribution. Linked and embedded Tableau views are followed within the declared host scope. V3 now opens View Data/export-option dialogs, discovers hidden column choices, bounds Tableau previews to one row, and verifies extra-field singleton lookups through dynamically selected filters. Final dataset exports are not invoked. A62 adds separate slow-load deadlines, published-view-first parameter selection, paused-view recovery and parameter freshness checks for every read.

See [Access discovery](access-discovery.md) for limits, recipes, verification meanings and examples.

See [schema-field and mark discovery](FIELD-DISCOVERY-a63.md): temporary all-values filters, field/source binding checks, bounded selected-mark probes, SDK failure detection, and hidden/generated field classification.
