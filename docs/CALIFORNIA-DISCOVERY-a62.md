# Magic Scraper v3 a62 — California loading and verified field discovery

Installed and verified November 3, 2026. V2 is intact.

## Result

California now completes automatic access discovery in **two fresh sessions on each of two public Tableau workbooks**: Find An Employer and Business Search. The installed CLI and a newly started installed MCP server were tested. No CSV/XLSX dataset export or bulk collection was invoked.

Find An Employer exposes the same **nine additional business attributes** in California that a61 verified in the default state: County, Metro Area, Zipcode, NaicsCode5, and NaicsTitle1–5. These supplement the 12 summary fields, for **21 business attributes with observed access paths**. City was already present; StateSelected is a calculated condition and is not counted as another business attribute. Thirteen schema entries still lack a verified read path.

| Workbook | Verified read paths | Verified dialog-option paths | Advertised summary rows, first / fresh | Discovery result |
| --- | ---: | ---: | ---: | --- |
| Employer — California | 14 | 3 | 1,635,404 / 1,635,404 | complete |
| Business — California | 7 | 3 | 50 / 50 | complete |

The advertised counts describe the current summary query, not a downloaded dataset or a completeness guarantee. The normal reader probe requests one row. Identity discovery samples up to three rows; scoped field checks use one row and a singleton relevant domain. Only names, counts, types, access recipes and evidence hashes appear in the final outputs.

## What fixed California

The trace showed the publisher still computing models when the earlier metadata timeout expired. Applying California took about a minute in an isolated diagnostic. Initial-parameter embedding also used a fixed 90-second readiness deadline and could fail before field discovery began.

A62 defaults to loading the published view first, then discovering, applying and confirming the requested parameter. `tableau_load_timeout` separately governs readiness, parameter changes, sheet activation, identity filtering and restoration; ordinary metadata reads retain a shorter timeout. The whole-run time, byte and request limits still apply. The engine does not stack retries against an unfinished selection. The optional initial-parameter strategy remains available.

The California example uses a 240-second load/selection allowance, 45-second ordinary read timeout, and 900-second total limit for both fresh passes. Defaults are 180, 30 and 600 seconds respectively. These are upper bounds, not waits inserted between successful calls. Command-level durations and outcomes are saved in each pass.

A first installed Business Search check verified its seven read paths in both fresh sessions but hit its overall time limit while restoring the full California view afterward. That final restoration alone took over 200 seconds. The final release restores filters only when another worksheet probe needs the context; after its last probe it closes the isolated context, avoiding the unnecessary full-view recomputation. The earlier partial report is preserved under `installed-business`.

A separate cleanup regression reproduced a pending browser callback and its `TargetClosedError` warning. The final release keeps interception installed until context closure, cancels and joins its remaining request callbacks, and records `context_closed`. The regression fails before the fix and passes afterward. Final public checks ran with asynchronous debug tracing and produced no unhandled callback/target-closed warning.

Final installed duration, including both fresh sessions:

- Employer: 372.4 seconds, versus 498.9 seconds before final-session disposal (complete).
- Business: 506.1 seconds, versus 900.0 seconds before final-session disposal (partial).

Actual installed phase timings:

- installed-employer-final: session 1: initial_load 5.682s, parameters 72.936s, isolate 40.005s, restore_identity 0s (context discarded); session 2: initial_load 10.446s, parameters 72.384s, isolate 35.837s, restore_identity 0s (context discarded)
- installed-business-final: session 1: initial_load 5.727s, parameters 215.529s, isolate 18.98s, restore_identity 0s (context discarded); session 2: initial_load 4.679s, parameters 205.64s, isolate 18.868s, restore_identity 0s (context discarded)

## Why parameter confirmation alone was insufficient

A separate diagnostic tried Tableau's documented pause-updates API. It changed the parameter to California quickly, but the reader still reported the earlier state's 55,127 rows. That shortcut was rejected.

A62 resumes a paused visualization before accepting selections. It checks native parameter values before and after readers and relevant-domain probes, and around View Data inspection. A paused state, failed resume, or changed parameter stops verification. Both contexts must record confirmed requested state before a path can receive `fresh_context_verified`. Second-session counts and scope checks are retained under `fresh_read_evidence`.

## How extra-field access is discovered

1. Discover the workbook, worksheets, source fields, parameters and filter capabilities through the live publisher SDK.
2. Resolve the requested state using live native/alias metadata and wait for selection to finish.
3. Probe summary/underlying/logical reader capabilities and inspect actual View Data/Crosstab dialogs. Viewer previews remain capped at one row; final export actions are blocked.
4. From a bounded summary sample, dynamically choose an available categorical identity filter. Require exactly one summary row with a confirmed non-limited count.
5. Query other filters' relevant domains. Accept a field lookup only when its domain has one value and the identity plus requested parameters still hold.
6. Restore the original filter before another worksheet probe; close the final isolated context and repeat discovery in an independent context. Regenerate all runtime handles; compare the field contracts and requested-state evidence.

No California-specific worksheet IDs, datasource IDs, business names, county names, NAICS codes or field lists are hardcoded into the discovery engine. California is an explicit requested parameter value in the example spec. The same process discovered the available paths on Business Search, whose schema and controls differ.

This is a verified access recipe for a single summary row. It is not proof that a business name always identifies one underlying entity, that every row is uniquely isolatable, or that all 35 advertised Employer fields are readable. Ambiguous values and publisher-denied readers remain unresolved. The engine does not claim that an unauthenticated standalone HTTP request can replace the publisher SDK session.

## Ready-to-use entry points

```sh
.venv/bin/magic-scraper discover-access \
  --spec examples/access-discovery-california.json \
  --out runs/new-access-map
```

The existing MCP tool is `discover_access_paths(request, output_dir)`. Its schema includes `tableau_parameters`, `tableau_load_timeout`, and `tableau_parameter_strategy`. For another workbook, change the URL and optional requested parameter values; the engine discovers the schema and lookup controls. `discover_dialogs`, `probe_enrichment` and `verify_fresh` remain enabled by default.

The installed MCP test used a controlled Tableau fixture with a deliberately slow parameter change. It verified an extra field in two fresh contexts through the newly started server and retained no fixture cell values. Public California checks used the installed CLI. Obscura was tried first and the governed browser capability probe selected Chromium.

## Validation and preservation

- **129 distinct relevant tests passed**: a 128-test regression run and the final 35-test discovery suite, including a multi-worksheet restoration test. The full 2,000-plus-test project suite was not rerun.
- Regression cases cover delayed selections, paused views, failed resume, parameter drift during readers/domains, one-row viewer requests, dialog field discovery, export prevention, native access and CLI/MCP contracts.
- Ruff passed; all 151 installed packages are compatible. No dependency version changed apart from this project's a61 → a62 update.
- **37,529 v2 files and 136 compatibility copies match their existing integrity baseline.**
- The failed a61 California reports remain preserved as historical evidence; this release supersedes their unresolved loading result.

## Sources

The inspected API capabilities follow [Tableau's embedding release notes](https://help.tableau.com/current/api/embedding_api/en-us/docs/embedding_api_release_notes.html), [parameter embedding documentation](https://help.tableau.com/current/api/embedding_api/en-us/docs/embedding_api_parameters.html), and [data reader documentation](https://help.tableau.com/current/api/embedding_api/en-us/docs/embedding_api_data.html). The paused-state problem and successful field access were established by the live and controlled tests described above.
