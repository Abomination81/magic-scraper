# Tableau discovery and collection — 3.0.0a9

V3 uses the Tableau Embedding API shipped by the target server to map a workbook and acquire paged data. The browser opens the published view, establishes its session, and calls supported data-reader methods. The inherited v2 VizQL parser is unchanged.

## Inspect, compile, collect

```sh
magic-scraper inspect-tableau \
  'https://tableau-ext.mt.gov/t/DOA/views/FindAnEmployerW3P/FindAnEmployer' \
  --out runs/montana-map
magic-scraper compile-api runs/montana-map/api-catalog.json \
  --operation OPERATION_ID --out runs/montana.recipe.json
magic-scraper harvest --recipe runs/montana.recipe.json \
  --max-pages 2 --out runs/montana-data
magic-scraper harvest --recipe runs/montana.recipe.json --out runs/montana-data
```

MCP adds `inspect_tableau_view(request, output_dir)`. Its catalog works with the existing `compile_api_recipe` and `harvest_api` tools. Static HTML discovery also recognizes published Tableau view pages and creates a candidate, but workbook inspection supplies the worksheet/table selection.

Inspection inventories published sheets, contained worksheets, summary columns, accessible underlying/data-source logical tables, filters and categorical domains, and parameter domains. It activates published sheets within its budget and restores the initial sheet. This changes the browser's view state; it does not publish or save the workbook. Access errors, unvisited sheets, and truncated domains are reported. Unsupported story traversal and other inaccessible metadata are not whole-workbook coverage.

Defaults are 10 published sheets and up to 10 contained worksheets/data sources per inspected sheet, 2,000 saved values per domain, 1,000 browser/robots requests, 100 MB counted response bodies, 5 MB per serialized SDK result, and 180 seconds. `--max-sheets`, `--max-domain-values`, `--max-requests`, `--max-total-bytes`, `--max-response-bytes`, and `--max-seconds` adjust these bounds. A domain can be larger than its saved preview; the inventory reports its observed count and truncation. The SDK obtains the domain before the saved-value limit is applied.

The verified Montana inventory used `--max-domain-values 60000 --max-response-bytes 20000000`. It saved all returned values in 12 filter domains, including 47,841 business-name choices, and all 52 State parameter choices. These are choices exposed by the current workbook, not independent employer totals or proof of every possible dependent filter state. Underlying table enumeration was denied and remains explicit deferred work.

## Select the intended data

Matching `/views/WORKBOOK/VIEW` or `/t/SITE/views/WORKBOOK/VIEW` URLs select `adapter: "tableau"` automatically. Use `adapter: "generic"` to retain an older generic job's behavior. A concrete example is [montana-employers.recipe.json](../examples/montana-employers.recipe.json).

The recipe's optional `tableau` object contains:

| Field | Meaning |
|---|---|
| `sheet` | Published dashboard or worksheet to activate; omit to keep the initial sheet. |
| `worksheet` | Contained worksheet name. Omission works only when exactly one is available. |
| `mode` | `summary` (default), `underlying`, or `datasource`. |
| `logical_table_id` | Selected table ID for underlying/data-source data. Omission works only with a single accessible table. |
| `datasource_id` | Data-source ID for `datasource` mode; otherwise omitted. |
| `filters` | Categorical selections: `[{"field":"Category","values":["Retail"]}]`. |
| `parameters` | Parameter names mapped to native values, such as `{"State":"30"}`. |
| `selection_order` | Optional ordered `[{"kind":"parameter","name":"State"}, ...]`; list each explicit parameter/filter exactly once. Omission preserves parameter-then-filter behavior. |

Use the inventory's native parameter values in recipes. In the tested Montana workbook, native State value `"30"` has the alias `Montana`. The bridge resolves native values to the aliases required by `Parameter.changeValueAsync` for aliased list parameters, then reads back the native value and refuses a silently clamped or mismatched selection. This translation was verified against the live Montana example and the browser fixture. Categorical selections are likewise checked after application. Empty/all-selection normalization that cannot establish the exact requested filter is rejected.

`summary` acquires worksheet aggregates. `underlying` uses the worksheet's selected logical table, and `datasource` uses the selected data source's logical table. Their scope and permissions differ. A denied underlying request never silently becomes a successful summary download. A data-source table can have different filter semantics from the visible worksheet; its selected mode stays in the recipe and every record.

Source URL filters, current view state, and explicit selections remain part of the acquisition. Default URL collection is **the selected view**, not every row in the backing database or every state/parameter combination. Reader metadata preserves the observed filters and parameter values. Changed recipe selections require a new job directory.

## Durable pages and verification

The adapter uses `getSummaryDataReaderAsync`, `getUnderlyingTableDataReaderAsync`, or `getLogicalTableDataReaderAsync`, followed by `getPageAsync` and `releaseAsync`. It requests at most 10,000 rows per page, validates the actual page layout, and handles a server that returns smaller fixed pages. Source counts, page counts, columns, selected filters/parameters, and required fields are checked.

Each page, its records, hashes, and collection state commit together in SQLite. Readers belong to their browser sessions. When resuming an unfinished download, V3 opens a new reader and replays **every committed page** before appending. If its content/order changed, collection stops instead of combining inconsistent offsets. This replay costs requests; raise a budget that cannot cover the saved prefix.

After acquisition, V3 opens another reader and compares every page with the stored records. Verification has its own durable cursor and can continue across invocations. Completion requires matching reader counts, all pages, schema, selection metadata, and page contents. `coverage: "reader_pages_and_count_reconciled"` describes this evidence. It does not claim independent business IDs or a transactionally consistent source snapshot. A source can change after a page is verified or retain cached data; snapshot consistency stays `unverified`.

Identical rows remain separate reader positions. Their `_tableau.row` value is an ordinal, **not a business identifier**. A completed local job verifies stored records/page hashes and re-exports without new requests. Choose a new directory for fresh remote data.

Request/time/record/output budgets leave resumable jobs. Rate-limit Retry-After is saved even without a profile. An oversized SDK page produces an explicit byte-limit stop without committing it; raise the response bound or use a smaller recipe page size in a new job. This release does not repartition an existing Tableau checkpoint onto a new page size. Server reader row/cell limits remain source constraints, not limits that the client can promise to remove.

## Output and field quality

Each JSONL record has:

- `values`: native values keyed by original Tableau captions.
- `formatted`: corresponding display values.
- `aliases`: supplied alias values where present.
- `_tableau`: worksheet, published sheet, kind, logical table/data-source IDs, and reader row position.

Captions such as `ATTR(Contact Title)` and `AVG(Latitude)` retain their aggregation semantics. Duplicate captions receive field-ID suffixes; `tableau-metadata.json` maps output keys to original field IDs/types. Dates and nonfinite native numbers use explicit tagged JSON objects when the SDK returns those JavaScript values. Native nulls remain null rather than becoming the displayed text `Null`.

`tableau-field-profile.json` counts populated, null, empty, and displayed asterisk values for each field. Asterisks in `ATTR` columns can indicate multiple aggregated values; they do not verify an individual contact. The report contains counts and artifact paths, not contact previews. SQLite, JSONL, metadata, and profile artifacts are private local files; they are not encrypted by this adapter.

## Access and browser behavior

`--profile` restores a prepared [access profile](SESSIONS.md). The default browser runtime probes Obscura first and selects Chromium when the required browser APIs are unsupported. The local synthetic host page imports the SDK from the same Tableau origin and embeds the published view. It does not modify the remote site's files or permissions.

Browser requests remain subject to host/private-address rules, robots, budgets, and an allowlist of Tableau session/read commands. Explicit recipe filters/parameters alter session state. Publishing, workbook saves, and arbitrary POST routes are not on that allowlist. New Tableau versions can introduce unrecognized commands; those produce recorded blocked requests rather than an unrestricted POST policy. Session identifiers are redacted from exported access URLs.

Browser response-body byte accounting occurs after transfer and is not a streaming hard cap. The serialized SDK result has a separate checked limit. Browser rendering and server reader preparation can consume memory beyond the Python page buffer. No million-row throughput or total-RSS benchmark is claimed.

## Live result and remaining scope

On November 1, 2026, the recovered Montana view yielded **55,127 selected summary rows over 111 pages**. The first run committed 1,000 rows; a resumed run acquired the rest and reconciled every page against another reader. All rows had a populated Business Name; 38,017 had populated first/last contact-name fields, and 32,175 had a populated contact title. These source fields do not independently prove current ownership, employment, or contact accuracy.

The live account was a public guest. Underlying worksheet/table access returned permission errors. Authenticated profiles, underlying and data-source collection, filters/parameters, interruptions, integrity errors, and rate limits are verified with a real-browser HTTP fixture, not a private Tableau account benchmark.

A10 adds [bounded parameter/filter batch orchestration](BATCHES.md). A11 adds [durable dependent-domain discovery](DEPENDENT-PATHS.md), which refreshes relevant categorical choices, preserves selection order, replays ancestor contexts, and performs a second verification pass before producing a complete manifest. All explicit selections are rechecked after the final operation, including whether later filters silently reset an earlier parameter.

Range/hierarchical/relative-date filters, story-point traversal, legacy servers without the supported reader APIs, alternate internal VizQL protocols, exports, custom views, source refresh, and stable cross-partition business identifiers remain further work. Inspecting a domain alone does not download it; compile or discover selected axes into a batch manifest and execute that manifest.

Sources: [data access and permissions](https://help.tableau.com/current/api/embedding_api/en-us/docs/embedding_api_data.html), [matching the server SDK](https://help.tableau.com/current/api/embedding_api/en-us/docs/embedding_api_get.html), [DataTableReader](https://help.tableau.com/current/api/embedding_api/en-us/reference/interfaces/DataTableReader.html), [parameter changes](https://help.tableau.com/current/api/embedding_api/en-us/reference/interfaces/Parameter.html), and [official reader example](https://github.com/tableau/embedding-api-v3-samples/blob/main/getDataTableReader.html).
