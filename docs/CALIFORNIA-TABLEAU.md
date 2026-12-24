# California Tableau: getting the rows and preserving the data

Observed November 2, 2026, Pacific time, in the public [Find An Employer workbook](https://tableau-ext.mt.gov/t/DOA/views/FindAnEmployerW3P/FindAnEmployer). This is a national workbook hosted by Montana: its State parameter exposes 52 choices. California is native value `6`.

## The important result

**The 100,000-row Data preview is not the end of the available summary data.** With California selected and no NAICS subdivision, the supported summary reader reported **1,635,404 rows**, in 3,271 pages of 500. The probe retrieved page 200 (rows 100,001–100,500) and page 3,270 (the final 404 rows). Both returned `limited=false` and the same 12-column schema.

This proves access beyond 100,000 and to the final page. It is a bounded sample, not a completed statewide collection or proof of every backing database record. Published filters remain in effect. A large Data export was canceled while processing; its actual statewide CSV row cap remains unverified.

The existing v3 reader already supports pagination and durable resume. It should use this route before partitioning by NAICS. Tableau documents [page-by-page summary retrieval](https://help.tableau.com/current/api/embedding_api/en-us/docs/embedding_api_data.html), including datasets larger than the convenience method's 400-page limit. [Underlying/logical readers have separate configurable limits](https://help.tableau.com/current/api/embedding_api/en-us/reference/interfaces/DataTableReader.html); their constraints must not be generalized to summary readers.

## Actual downloads compared

To compare formats under an identical manageable selection, the probe selected **California / ALPINE COUNTY**, preserving other published filters. It collected all 83 summary rows and downloaded Data CSV, Crosstab CSV and Crosstab Excel.

| Interface | Observed rows / fields | Material behavior |
|---|---:|---|
| Summary API reader | 83 / 12 | Native values, formatted values, field IDs and aggregation semantics remain distinct. |
| Data → Download | 83 / 12 | Precise coordinates; downloaded `.csv` is actually UTF-16LE with tabs. |
| Crosstab → CSV | 83 / 12 | Different column order; latitude/longitude rounded to one decimal place. |
| Crosstab → Excel | 83 / 12 | Precise raw coordinates despite a one-decimal display format; repeated cells use declared merges. |

All 12 field names are present across these sampled exports. The ten non-coordinate fields reconcile across both CSVs. Data CSV matches the reader's export projection, including numeric coordinates. Excel reconciles after expanding only its declared merged ranges and normalizing CR/LF address line endings. Crosstab CSV reconciles only after intentionally rounding coordinates; its discarded precision cannot be restored from that file alone. Original files remain unchanged.

The public Data window exposes only a Summary tab and 12 fields; Show Fields offers the same 12. This does not establish access to full underlying tables. The earlier SDK inventory reported underlying/table access unavailable. The official [View Data guide](https://help.tableau.com/current/pro/desktop/en-us/inspectdata_viewdata.htm) distinguishes preview row counts from export size and explains selection/table scope.

## What v3 should do automatically

1. **Inventory each data interface.** Record sheet/table, selected state and filters, native field IDs, captions, types, aggregation, declared counts, page support and observed limitations. Identify Data, Crosstab, Excel and API results by their semantics, not filename extension.
2. **Prefer the most complete precise reader.** For this California summary, use a single reader and stream its pages. Store native values and field IDs, checkpoint committed pages, verify the advertised count, and retain the existing second-reader comparison. Never treat a UI preview count as a source total.
3. **Compare exports on a small identical selection first.** Detect reordered columns, rounded values, aliases, blank/null conversion, line endings, merged cells, extra fields and changed row grain. Select the richest representation for each field while preserving original artifacts and provenance. Do not merge businesses by name alone.
4. **Partition only when an actual interface requires it.** If an accessible reader/export has a demonstrated cap or consistently fails at a particular size, choose observed relevant domains automatically. Split oversized branches, preserve null/unclassified buckets, checkpoint work, and verify coverage/overlap. Use the existing adaptive collector rather than hand-entering NAICS digits. Do not infer exhaustive raw-record coverage by adding aggregate row counts.
5. **Handle missing attributes separately from pagination.** NAICS, county and ZIP filters can expose useful context absent from the summary columns. First look for an accessible richer table/export. Otherwise, retain verified filter membership as contextual evidence, with ambiguity explicit. Filtering can change aggregation grain; a filter value must not silently become an asserted raw-record attribute.
6. **Make completion precise.** Report rows acquired versus advertised, fields covered versus requested, unresolved interfaces, and precision differences. “All summary rows under this selection” is a meaningful claim; “the whole website database” is not established by this experiment.

## Existing implementation and concrete next work

V3 already has the supported Tableau reader, resumable page collection, second-reader verification, adaptive categorical partitioning, native spreadsheet extraction and the new local coverage audit. This investigation did not change those frozen production modules. The browser probe allowed the observed read/export commands only in its own process. A production UI-export adapter and automatic multi-interface reconciliation remain implementation work.

The v2 function `harvest_underlying()` actually submits `isSummaryTable=true` and defaults its own `top_n` to 100,000. Its label and comment should not be treated as proof of underlying access or a universal server limit. V2 remains untouched.

See [Tableau collection](TABLEAU.md) for runnable examples. The historical selection was a sample. Check the live count and the collection budget before starting a new run.
