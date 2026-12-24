# Automatic Tableau acquisition

Version 3.0.0a33 connects an observed published Tableau view to a resumable interface inventory and concrete reader collection jobs. Enable `tableau` in a new `acquire-site` workflow; the same contract is available through `acquire_discovered_resources` over MCP. V2 and workflows without this option retain their existing behavior.

```sh
.venv/bin/magic-scraper acquire-site --spec examples/acquisition-tableau-montana.json --out runs/montana-auto
```

Repeat to resume. The example starts with the public view recovered during the earlier Montana investigation, selects its Employer worksheet, and initially collects one reader page per invocation. Raise `harvest.max_pages` to finish the collection in a larger run. `jobs.jsonl` identifies the inventory and reader jobs and their immutable artifact paths.

## Recognition and selection

With `"tableau": {}`, a published `/views/workbook/view` or `/t/site/views/workbook/view` resource needs positive Tableau HTML evidence before native inventory begins. Explicit `tableau.origins` lets known Tableau deployments enter the native worker directly, including authenticated views whose static fetch cannot supply that evidence. Origins classify observed links; they do not grant network scope. Discovery's URL, seed URLs, allowed hosts, depth, address policy and robots policy still apply. Links may come from pages, imported reports, acquired records or document hyperlinks. Identical concrete view URLs share an inventory, while their referring resources remain associated; ordinary URL fragments do not duplicate a reader source.

| Option | Default | Meaning |
|---|---|---|
| `sheets`, `worksheets` | `["*"]` | Case-sensitive glob selectors for published sheets and their worksheets |
| `modes` | `["summary"]` | Requested summary, worksheet underlying, or datasource logical-table interfaces |
| `include_domains` | `true` | Capture available filter domains alongside current filters and parameter choices |
| `max_units_per_run` | `20` | Captured or verified sheet/worksheet units per invocation |
| `max_sheets`, `max_worksheets` | `1000`, `10000` | Bounds on scheduled interface units |
| `max_datasources`, `max_tables` | `1000`, `10000` | Bounded source/table lists in each metadata response |
| `max_domain_values` | `2000` | Values retained per parameter/filter domain; truncation remains explicit |
| `max_operations` | `100000` | Concrete reader recipes exported per inventory |

Summary, underlying and datasource readers can overlap and have different permissions and granularity. They remain distinct jobs with source lineage; their row counts are not added into a claim of unique records. Parameter/filter choices are inventoried, but this feature does not automatically enumerate their Cartesian product. Existing dependent-path and adaptive collection tools handle explicit partition exploration.

## Resume and verification

The worker checkpoints workbook, published sheet and worksheet metadata separately. Captured units must match a second observation in a fresh browser context before becoming reader candidates. The published-sheet list is rechecked. Metadata changes, duplicate identifiers, changed bounded prefixes and corrupted checkpoints cannot become accepted inventories. Story interfaces remain explicitly unsupported.

Limits may be raised in place. A larger domain/table/source limit recaptures the affected unit and checks that its old prefix is unchanged before verification. A larger sheet/worksheet bound adds only the previously deferred units. `retry_failed: true` retries inaccessible metadata without discarding other verified work. A domain permission error or truncation keeps the inventory partial; verified reader candidates can still run and report their own access and data coverage.

When current filter and parameter metadata is available, each recipe carries `tableau_state_hash`. Its first reader must match the inventoried selection before any rows are committed. This detects changed published defaults without guessing new filter commands. Each data job retains the existing row-count reconciliation, committed-page replay, second-reader comparison and field-population evidence. Inventory verification alone does not prove data completeness.

Inventory and child collection share the workflow's remaining request, response-byte and time budgets. Inventory has separate metadata-unit, record-size, checkpoint-size and validation bounds. A browser startup stopped by its request/byte ceiling now exits promptly instead of waiting for the normal interactive-ready timeout. Completed reuse verifies local checkpoints and immutable snapshots and opens no browser; it does not test remote freshness.

## Credentials and renewal

Profiles and host scope come from `discovery`. The native worker selects the exact scoped view binding and preserves its opaque ID in every reader recipe. Runtime session IDs are not job identities. Other views, unsupported commands and credential redirects retain the [Tableau access restrictions](TABLEAU-ACCESS.md).

`tableau.session_repairs` accepts declared `PrepareSessionRequest` workflows. Inventory requires one unambiguous workflow with a typed probe for that view. Reader repair requires the exact view and data selection. A generic HTTP probe or a probe for a sibling worksheet is not silently treated as equivalent.

Set `derive_reader_probes: true` to explicitly allow adding the inventory-selected reader to an otherwise uniquely matching view-renewal workflow. Original probes remain mandatory; the added probe checks a bounded reader sample and permits a genuinely empty reader. Existing probe-count limits still apply. Ambiguous matches fail before renewal. Repair and replay use the same invocation budgets; cooldowns are not cleared by renewal. The global `harvest.session_repair` is also considered when it matches.

## Artifacts and evidence

Each native job retains `job.sqlite3`, `inventory.jsonl`, `workbook.jsonl`, `operations.private.jsonl` and `job.json`. The private operation manifest is executable; keep it with the private job directory. Aggregate exports sanitize sensitive fields. The workflow snapshots inventory, operations and result reports before creating children. Each child association contains its inventory job/unit, metadata hash, contract hash, operation ID and immutable artifact receipts. Child datasets remain separate and traceable.

The a33 local MCP proof discovered two worksheets, resumed bounded inventory and row work, collected **10,003 and 5,001 exact rows**, renewed one expired header session, and reused the completed workflow with zero requests. The public Montana workflow inventoried the selected Employer interface, expanded the business-name domain from a 2,000-value prefix to **47,841 values**, and collected **55,127 rows**. Its dataset is byte-identical to the earlier completed public dataset. The build report records full test and request counts.

Coverage is limited to selected SDK-published interfaces and accessible reader data. This is not whole-site completeness, a hidden/unpublished-sheet enumerator, a permission grant, or an atomic server snapshot. SDK-returned metadata/body bounds are logical safeguards rather than hard process-memory, disk/WAL or wire-byte quotas. The public example explicitly disables robots checks for this API/browser trial; that setting is visible in the spec and does not alter the default policy.

Official interfaces: [Workbook](https://help.tableau.com/current/api/embedding_api/en-us/reference/interfaces/Workbook.html) and [Worksheet](https://help.tableau.com/current/api/embedding_api/en-us/reference/interfaces/Worksheet.html). Published sheets can include tabs hidden in the UI when still published; unpublished resources are outside this contract.
