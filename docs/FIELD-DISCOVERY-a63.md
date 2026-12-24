# Magic Scraper v3 a63 — investigation of the 13 unverified fields

The Employer view now has a verified access path for **State Code**, reducing its unverified entries from 13 to 12. The separate Business Search view exposes **State Abbrev, State Name, City, and State Code** through the same automatic method. Those results were reproduced in independent fresh sessions, including California. The two workbooks publish different source identities; matching captions are not proof of matching records or interchangeable sources.

## What changed

1. **Automatic source-field probes.** The engine discovers source fields with no observed read path, isolates one summary row, and tries a temporary all-values categorical filter on suitable fields. It confirms the created filter's native field and datasource IDs before reading its relevant domain. Verification requires exactly one domain value, unchanged summary data and prior filters, confirmed parameters, and repetition in a fresh context.
2. **Selected-mark reader discovery.** After isolating a row, it selects that identity and inspects the returned mark-data columns. It accepts exactly one returned mark with the same identity. This provides a separate access path; on these live views it repeated the summary columns. A controlled site demonstrated discovery of an additional mark-only field.
3. **Explicit SDK failure handling.** A failed Tableau request can leave its SDK promise pending. The engine now correlates small error envelopes with the active field probe and reports the failure promptly. It discards raw error messages and connection details. It checks state before continuing and stops if state is uncertain or changed.
4. **Field classification and stronger verification.** Reports retain hidden/generated/calculated status, dimension/measure role, and discrete/continuous type. Generated fields stay on existing reader paths. Continuous measures are not forced into categorical filters or given invented numeric bounds. Coverage separates generated fields from ordinary source fields.

No workbook names, business field names, state names, or datasource IDs are hardcoded into these methods. They are available through both `discover-access` and the `discover_access_paths` MCP tool.

## All 13 Employer entries

The following results belong specifically to Find An Employer with California selected. “Not verified” is not a claim that no access method can ever exist.

| Field | SDK classification | Finding |
| --- | --- | --- |
| State Code | Visible source dimension | Verified singleton relevant domain in both California sessions; exact source/field binding confirmed. |
| NaicsCode1 | Hidden source dimension | HTTP 400 / DataSourceConnectionAttempt in both California sessions; no verified Employer read path. |
| NaicsCode2 | Hidden source dimension | HTTP 400 / DataSourceConnectionAttempt in both California sessions; no verified Employer read path. |
| NaicsCode3 | Hidden source dimension | HTTP 400 / DataSourceConnectionAttempt in both California sessions; no verified Employer read path. |
| NaicsCode4 | Hidden source dimension | HTTP 400 / DataSourceConnectionAttempt in both California sessions; no verified Employer read path. |
| State Abbrev | Hidden source dimension | HTTP 400 / DataSourceConnectionAttempt in both California sessions; no verified Employer read path. A separate Business Search source exposes this field name; verified separately in California. |
| State Name | Hidden source dimension | HTTP 400 / DataSourceConnectionAttempt in both California sessions; no verified Employer read path. A separate Business Search source exposes this field name; verified separately in California. |
| ID | Hidden source dimension | HTTP 400 / DataSourceConnectionAttempt in both California sessions; no verified Employer read path. |
| Measure Names | Tableau generated field | Not exposed by the observed readers. New categorical filtering skipped to preserve view structure. |
| Latitude (generated) | Tableau generated field | Not exposed by the observed readers. New categorical filtering skipped to preserve view structure. |
| Longitude (generated) | Tableau generated field | Not exposed by the observed readers. New categorical filtering skipped to preserve view structure. |
| Measure Values | Tableau generated field | Not exposed by the observed readers. New categorical filtering skipped to preserve view structure. |
| Geometry (generated) | Tableau generated field | Not exposed by the observed readers. New categorical filtering skipped to preserve view structure. |

The original seven hidden fields all failed the actual read-capability probe; their presence in source metadata alone is not evidence of read access. `DataSourceConnectionAttempt` identifies the server's error category. It does not establish whether the cause is a database connection, credentials, extract contents, or publisher configuration.

The five generated entries are Tableau system constructs. They are distinct from the normal Latitude and Longitude business columns already visible in the Employer summary. A development probe of Measure Names changed the view, and the state check rejected that attempt. The final engine recognizes generated fields before applying a new filter.

## Fresh public verification

Each row below used two new browser contexts, independently rediscovered identifiers and reapplied the requested state. All runs completed their bounded inspection with no deferred work. A completed inspection can still contain unresolved field access.

| Run | Verified read paths | Newly verified dynamic field paths | Unverified field entries | Elapsed |
| --- | ---: | --- | ---: | ---: |
| installed-employer-california | 16 | State Code | 12 | 464.0s |
| installed-business | 12 | City, State Abbrev, State Code, State Name | 11 | 125.3s |
| installed-business-california | 12 | City, State Abbrev, State Code, State Name | 11 | 596.6s |

The Employer result includes 12 summary business attributes, nine previously verified additional attributes, and the newly verified State Code: **22 business field definitions**, plus the calculated StateSelected condition. Some summary columns are aggregated or formatted, including separate formatted Phone Number and raw Telephone Number fields. These are access-path proofs for a bounded sample, not population-wide completeness or entity uniqueness guarantees.

Business Search publishes `Employer (LMIReportingPROD)` with a different source ID; Employer publishes `FindEmployer (LMIReportingPRD)`. State Abbrev and State Name are visible dimensions in Business Search and hidden in Employer. The new engine discovers and tests these differences instead of treating hidden status as a universal rule. No record join across the workbooks was attempted or implied. Business Search also advertises a `Page` parameter and its summary reader exposes a 50-row page. That is distinct from Employer, whose California summary reported 1,635,404 rows; summary-column previews requested one row, while identity discovery sampled at most three rows. Neither count is proof of complete underlying-data access.

## Access procedure

The new path uses the publisher's SDK in a fresh session:

1. Discover the workbook, worksheet, source fields, filters and parameters.
2. Apply and verify the requested parameters, then choose a bounded identity sample from existing summary columns.
3. Apply that identity filter and require exactly one unlimited summary row.
4. For an eligible unused source field, call `applyFilterAsync(fieldName, [], FilterUpdateType.All)`.
5. Rediscover that categorical filter and confirm `getFieldAsync()` resolves to the exact source and native field ID.
6. Call `getDomainAsync(FilterDomainType.Relevant)` and require a singleton result. Recheck the summary row, prior filters and parameter state.
7. Repeat discovery in a second context. Dispose of the session; never save sampled cell values.

The mark path instead calls `selectMarksByValueAsync` for the proven identity and `getSelectedMarksAsync`, then requires a matching single mark and stable worksheet state. Recipes retain selectors, source/field IDs, commands, parameter choices, field schemas and evidence. They do not retain sample values or live runtime handles. Rerunning `discover-access` reestablishes the required isolation and current identifiers; a bare saved SDK command is not a standalone HTTP replay recipe.

New defaults are `probe_schema_fields=true`, `max_schema_field_probes=20` per worksheet, and `probe_selected_marks=true`. Existing time, request, byte and field bounds still apply. These methods depend on successful summary-row isolation; they do not force reads on an unbounded view.

Run the installed California example:

```sh
.venv/bin/magic-scraper discover-access --spec examples/access-discovery-california.json --out runs/california-access
```

## Other routes investigated

- Existing View Data and Show Fields paths still exposed only the summary fields for Employer. Underlying/logical table readers remained restricted, and VDS metadata required authentication.
- Direct source-field reference variants and categorical-domain wrappers did not establish additional read paths. Failed experimental private-binding approaches were not added to the production engine.
- Documented legacy worksheet and datasource `getUnderlyingDataAsync` methods were tested with `maxRows=1` on both workbooks. After admitting their exact observed read commands in the isolated diagnostic, both returned permission errors. They did not expose the remaining fields and were not installed as a new default fallback.
- The separate Business Search workbook supplied useful alternate field access. Its different source identity is preserved in the evidence; the engine does not merge fields across unrelated sources based on their names.

## Validation and limits

The earlier broad regression run passed 136 tests. After the final fixes, all **46 focused discovery tests passed**; 140 distinct tests were exercised across these runs. The whole repository suite was not rerun. The new tests cover successful hidden-field and mark-only access, a failed HTTP request whose SDK promise never settles, wrong source binding, ambiguous domains, summary drift, stale selected marks, multirow mark results, probe limits, continuous measures, generated fields and fresh worksheet wrapper objects. Ruff passed on the changed implementation and tests.

A newly started installed MCP server exposed all 32 tools and successfully reproduced hidden-field discovery, mark-only discovery, and explicit failure reporting in two fresh fixture contexts. No sentinel record values or probe tokens appeared in its saved report.

SHA-256 comparisons confirmed **37,529 v2 files and 136 compatibility copies unchanged**, excluding the documented generated/cache directories. Only the local v3 package version changed from a62 to a63; dependency versions did not change.

No dataset export was invoked. Normal page loading and bounded reader/viewer previews still transfer their normal responses. Sample values are used transiently in the browser to prove identity and stability; final artifacts contain metadata, counts and recipes. These results do not establish bypass of row caps, full-dataset access, or that every advertised field is readable.

## Sources

The SDK methods and field properties were checked against Tableau's [filtering guide](https://help.tableau.com/current/api/embedding_api/en-us/docs/embedding_api_filter.html), [mark-selection guide](https://help.tableau.com/current/api/embedding_api/en-us/docs/embedding_api_select_marks.html), [Field reference](https://help.tableau.com/current/api/embedding_api/en-us/reference/interfaces/Field.html), and [DataSource reader reference](https://help.tableau.com/current/api/embedding_api/en-us/reference/interfaces/DataSource.html). Their availability on these workbooks was established by the live tests above.
