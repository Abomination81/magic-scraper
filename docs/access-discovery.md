# Access discovery

Version 3.0.0a63 adds automatic View Data/export-dialog inspection and verified extra-field lookups to the discovery-only workflow. Supply a URL; the engine finds schemas and read paths, then repeats discovery in independent browser contexts and compares the exact path and field contract. No workbook, worksheet, datasource, field names, API routes or site-specific control selectors are hardcoded.

```sh
magic-scraper discover-access 'https://example.com/catalog' --out runs/access
magic-scraper discover-access --spec examples/access-discovery.json --out runs/access-custom
```

The MCP tool is `discover_access_paths(request, output_dir)`. Python callers use `await discover_access(AccessDiscoveryRequest(...), output_dir)`. Use an empty output directory. CLI exit 0 means the bounded discovery finished, not that the whole site or all data is accessible; exit 2 retains partial/unavailable results.

## What it discovers

- **Ordinary sites:** bounded read controls, tabs, menus, links, frames and scroll actions; observed REST/GraphQL requests and their response field paths; declared API candidates from existing static discovery. Each observed request is tied to the action sequence that triggered it. Mutations and unknown POSTs remain blocked. Explicit read POST allowlists are available in the spec.
- **Tableau:** published sheets, worksheets, datasource schema fields, summary columns, filter/parameter metadata, relevant categorical filter domains, underlying and logical table identifiers, and summary/underlying/logical reader contracts. Each available reader requests one row and discards its cells in the browser. The same adapter applies to discovered linked or embedded workbooks within the permitted host scope.
- **Dialogs and column choosers:** opens recognized View Data, export-options and column controls; inventories field choices and format choices across inline dialogs, frames and owned popups. The Tableau adapter uses the publisher SDK to open View Data and Crosstab, reads advertised tabs, reveals bounded unchecked Show Fields choices, and forces the viewer preview request to one row before it reaches the server. It never clicks the final Download/Export button. Unknown preview-limit formats fail closed. Export-file routes are blocked; ordinary Tableau rendering layout routes remain available.
- **Extra-field lookups:** samples up to three summary rows, discovers a usable categorical filter from actual summary columns, and tries to isolate one summary row. It then reads other filters’ relevant domains. A lookup is verified only if the summary count is exactly one with a confirmed non-limited count, the original identity filter still holds, and the domain contains exactly one value. Raw sample/domain values stay in browser memory. Filters are restored before another worksheet probe; the final isolated context is closed without recomputing the full view. Multi-value domains remain unresolved.
- **VDS:** obtains transient handles from the publisher SDK and tries the documented metadata endpoint with the discovered workbook datasource ID. Successful metadata can reveal hidden fields; it does not prove query permission. Handles and cookies stay in memory. A 401/403 remains an explicit path prerequisite.

For Tableau VDS, the implementation follows [workbook datasource metadata](https://help.tableau.com/current/api/vizql-data-service/en-us/docs/vds_get_data_source_info.html) and [embedded session headers](https://help.tableau.com/current/api/vizql-data-service/en-us/docs/vds_embedded_viz.html). `X-Session-Id` and `Global-Session-Header` are rebuilt for the current context. No database connection is attempted.

## Artifacts and meaning

`access-map.json` contains paths, fields, fresh-check results, pass metrics, limitations and deferred work. `access-recipes.json` contains the portable access instructions. `evidence-manifest.json` binds both files with SHA-256 hashes.

A browser recipe consists of its entry URL, frame selectors, action steps, endpoint structure, parameter names, operation name and response row path. Replaying the page actions regenerates tokens, variables and request bodies. It is not a claim that a bare HTTP request can bypass the browser. Tableau recipes identify the dynamically discovered sheet, worksheet, source/table and metadata/reader command. These commands are implemented in the versioned bridge; rerun `discover-access` to rediscover and reverify their current identifiers.

| Result | Meaning |
| --- | --- |
| `fresh_context_verified` | Both contexts exposed the same field contract through the same observed read path. |
| `fresh_metadata_verified` | Both contexts exposed identical dialog field/format choices; row access is not implied. |
| `schema_changed` | The path repeated, but its field contract changed. |
| `not_rediscovered` | The second bounded run did not find that path. |
| `not_proven` | Metadata was only advertised, a capability was denied, or a successful read was not established. |
| `not_checked` | Fresh verification was disabled or its budget was exhausted. |
| `first_seen_during_verification` | Newly found in the second pass; still needs another check. |

Each path includes its scope. `relevant_domain_for_one_summary_row` proves a singleton lookup for that summary row, not a unique underlying entity or complete dataset. The identity filter itself is excluded from domain probes: Tableau may omit a filter’s own constraint when computing its relevant domain. Other field filters can likewise broaden their own domains; multiple values remain unresolved. A filter domain exposes distinct allowed values, not complete entity rows. Summary readers expose worksheet fields; `includeAllColumns` does not turn them into unrestricted datasource readers. Source-qualified native field IDs link schema declarations to observed paths. Ambiguous field names remain separate. A metadata-only VDS result remains advertised until a query is independently proven.

## Bounds and access

Default limits: 600 seconds across all passes, 1,000 requests, 100 MB metered response bodies, 5 MB per captured response, three targets, eight UI states, 24 UI actions, depth three, six Tableau sheets, 12 worksheets per sheet, eight sources per worksheet, five tables per inventory, 500 fields and four filter-domain probes per worksheet. Browser static discovery also respects the inherited page/depth/asset limits. Initial browser passes reserve time for discovered Tableau targets. The byte meter measures captured response bodies, not all browser traffic.

`verify_fresh` defaults to true. Browser `auto` probes Obscura first and falls back to Chromium for unsupported browser capabilities. Named access profiles can restore the user's authorized login in a newly created context; v3 does not reuse a previous Tableau runtime handle. Permissions, robots rules, request scopes, private-address checks and existing transport policies apply. Fields can be advertised while their access remains unresolved.

Only final metadata artifacts are retained. Viewer/reader responses necessarily transfer small data previews, and normal page loading transfers its normal responses; “no dataset download” means no CSV/XLSX/dataset export or bulk collection. Some filter-domain APIs have no server-side row-limit option; scope them first and enforce the existing response/total-byte budgets. Temporary DOM snapshots and concrete request templates are removed when a pass exits. Ordinary-page discovery necessarily receives the page's normal API responses; it does not export those records. Source field names, selectors and user-supplied form values can appear in recipes. Do not put credentials in selectors or form values; use an access profile.

## Current boundaries

The engine does not prove full-site coverage, bypass row caps, enumerate every possible filter combination, or guarantee every advertised field is readable. Recognized dialogs and column choosers are supported; unusual custom controls, canvas-only dialogs and closed shadow roots may need another adapter. UI choices are advertised metadata until a separate bounded read proves access. A `complete` run means bounded inspection finished, even when some paths need permissions. Budget/depth/domain limits are recorded as `partial`.

Dynamic selectors, signed URL path segments, unrecognized error objects and ambiguous field aliases remain site-specific risks. Fresh matching checks field names/types and request/action identity; it does not prove identical record populations, stable semantics, pagination completeness or direct HTTP replay. V2 files, compatibility adapters and global MCP registration remain untouched.

## Selecting a Tableau parameter state

Pass optional `tableau_parameters` in a JSON spec, for example `{"State":"California"}`. The default strategy first loads the published view, discovers the live parameter definitions, then applies and confirms requested values. This avoids forcing a large parameter selection into the initial embedding handshake. `tableau_parameter_strategy="initial"` retains the optional `viz-parameter` path. Matching values are not reapplied. Parameter names and allowable values come from the live workbook. Aliases resolve to native values; the current value is checked before discovery continues. Every recipe records the selected parameters and both fresh contexts apply them independently. `examples/access-discovery-california.json` targets Find An Employer with California selected. No California, state code, worksheet name or field name is embedded in the engine. Large state changes can take over a minute; the California example sets `tableau_load_timeout=240` for loading/selection, `timeout=45` for ordinary metadata reads, and a 900-second total budget. A timed-out context stops rather than stacking requests.

New options default to `discover_dialogs=true`, `max_dialogs=2` (View Data and Crosstab), `max_dialog_variants=8`, `probe_enrichment=true`, `max_identity_samples=3`, and `max_enrichment_fields=20`. Set `follow_links=false` for a focused table inspection. Set `probe_enrichment=false` to inspect controls/readers without temporary identity filtering. Failures to restore a temporary identity before a later probe stop that context. The last probe discards its isolated context instead; evidence records `skipped_final_context_disposal` and confirms `context_closed`. Browser request callbacks are drained at shutdown while interception remains installed. Exclude-mode identity filters are skipped because their original semantics cannot be preserved by a Replace operation.

## What the live employer-table test established

The View Data preview exposes the same 12 summary fields. A separate discovered access path exposes nine additional attributes: County, Metro Area, NaicsCode5, NaicsTitle1–5, and Zipcode. The engine dynamically selected Business Name as the identity filter, proved a single summary row, then obtained singleton relevant domains for those fields. Both fresh contexts independently reproduced the lookup. City and the calculated StateSelected condition were also available; City was already a summary field. Other datasource-schema declarations remain unproven if their reader is permission restricted. This is discovery evidence for how to access fields, not an export of employer records or a guarantee that every record is uniquely isolatable.

The generic DataTables example exposed all six field choices, including a hidden Salary column, without requesting an export. Its public demo scripts are blocked by its robots policy, so that particular live test used the explicit per-run `respect_robots=false` option. The engine default remains true; the initial default-policy attempt correctly reported incomplete discovery. Generic export-dialog and Tableau popup behavior is also tested against controlled local sites.

Initialization follows [Tableau parameter embedding](https://help.tableau.com/current/api/embedding_api/en-us/docs/embedding_api_parameters.html). Show Fields requests and their selected field IDs are recorded separately so repeated previews cannot overwrite a different field contract.

## Slow loads and stale-view checks (a62)

`tableau_load_timeout` defaults to 180 seconds and applies to initial readiness, resuming paused updates, parameter changes, sheet activation, identity filtering and filter restoration. The total `max_seconds`, request and byte budgets still cap the whole run. Ordinary metadata calls retain their shorter `timeout`. The engine waits for a selection to finish; it does not retry it in the same busy context.

A paused visualization can show a changed parameter while its readers still return the previous state's data. Discovery resumes updates before accepting requested parameter selections. It checks the actual native parameter values before and after readers and domain probes, and around View Data inspection. A changed parameter or paused update state stops verification. The saved artifacts contain command durations and outcomes, with no sample/domain values.

The original a61 California timeout findings are preserved in `DIALOG-DISCOVERY-a61.md`. Current California evidence and verified scope are in `CALIFORNIA-DISCOVERY-a62.md`.


## Additional schema fields and mark data (a63)

After proving one summary row, `probe_schema_fields=true` discovers source fields that have no observed read path. It applies a temporary all-values categorical filter, verifies its field/datasource binding, and reads its relevant domain. A lookup is accepted only if its domain contains one value, the summary row and prior filters remain unchanged, and requested parameters remain confirmed. No field names or datasource IDs are embedded in the engine. Generated Tableau fields use existing readers only: creating filters on synthetic fields such as Measure Names can change the view structure. Continuous fields and measures are reported as inapplicable to the categorical method; the engine does not invent range bounds.

`probe_selected_marks=true` selects the isolated identity through the publisher SDK and inspects its mark-data columns. A mark read requires one returned mark with the same identity, unchanged summary data, and unchanged filters. This can expose fields specific to mark data on other views. Results contain field metadata and counts, not sampled cell values.

`max_schema_field_probes` defaults to 20 per worksheet. These probes still obey the global time/request/byte limits and the separate Tableau load timeout. An actual HTTP failure can finish a probe even when the SDK leaves its promise pending. Failures are correlated with the active probe and their raw connection messages are discarded. Unconfirmed state or a timeout stops the context.

The report retains SDK `hidden`, `generated`, `calculated`, `role`, and `column_type` metadata. Coverage separates unverified generated fields, unverified non-generated fields, and entries without classification. Hidden does not automatically mean unreadable; the probe tests the actual published capability. Repeated failure evidence is retained for both fresh sessions. See [field investigation and validation](FIELD-DISCOVERY-a63.md).
