# Magic Scraper v3: automatic dialog and extra-field discovery

Installed version: **3.0.0a61**, verified November 3, 2026. V2 is intact.

## The extra-field access path is proven

The installed engine independently discovered and verified these **nine additional Employer attributes in two new browser contexts**:

| Field | Access discovered |
| --- | --- |
| County | Singleton relevant filter domain after isolating one summary row |
| Metro Area | Same |
| NaicsCode5 | Same |
| NaicsTitle1 | Same |
| NaicsTitle2 | Same |
| NaicsTitle3 | Same |
| NaicsTitle4 | Same |
| NaicsTitle5 | Same |
| Zipcode | Same |

The normal summary/View Data preview exposes 12 fields. This gives access paths for **21 business attributes**, plus the calculated `StateSelected` condition. City was also retrieved through a scoped domain but was already in the summary, so it is not counted twice. The source advertises 35 field identities; **13 still lack a verified read path**. Schema visibility alone is not treated as data access.

The live engine chose Business Name from actual summary/filter metadata; no employer name, worksheet, datasource identifier or field name is hardcoded. It sampled at most three summary rows, applied a candidate identity filter, confirmed a non-limited summary count of exactly one, and queried other filters' relevant domains. It required one domain value and rechecked the identity filter before accepting each lookup. Values remained in browser memory. The original filter was restored, and the entire discovery repeated in an independent context.

This proves a lookup for one summary row. It does not prove that every business name uniquely identifies an underlying entity, that every record supports the same lookup, or that the whole datasource is accessible. Ambiguous domains and unknown row limits remain unresolved. The identity filter's own domain is excluded because Tableau can omit its own filter constraint when computing relevant choices.

## Implemented

- Automatic Tableau View Data and Crosstab dialog opening through the publisher's embedding SDK.
- Actual viewer tab, Show Fields and format-option discovery, including owned popups and frames.
- Bounded selection of unchecked Show Fields choices; each resulting field contract has its own recipe.
- A network guard forces recognized View Data preview requests to **one row**, including JSON and multipart request bodies. Unknown preview-limit shapes are blocked. Final Download/Export actions are not clicked, and known export routes are blocked.
- Generic View Data/export-dialog/column-chooser discovery, with portable UI steps and field/format metadata. Observed API responses remain tied to the actions that triggered them.
- Dynamic single-summary-row filter-domain lookups for fields absent from the visible table.
- Optional parameter selection, alias resolution, initial-render parameter configuration and confirmation of the resulting state. No redundant change is issued when the parameter already matches.
- Fresh-session verification distinguishes readable field contracts (`fresh_context_verified`) from repeatable dialog choices (`fresh_metadata_verified`).

No new packages, external services, credentials or global MCP settings were added. Existing CLI and MCP entry points expose the new options.

## Installed live results

| Target | Fresh contexts | Verified read paths | Verified dialog-option paths | Result |
| --- | ---: | ---: | ---: | --- |
| Find An Employer, published default state | 2 | 14 | 3 | Complete within requested bounds; nine extra business fields verified |
| Business Search, published default state | 2 | 7 | 3 | Complete within requested bounds; its own filters and field contracts discovered automatically |
| Official DataTables column-visibility demo | 2 | 0 | 1 | All six field choices found, including hidden Salary; wider exploration remained partial |
| Installed MCP against controlled API/export-dialog site | 2 | 1 | 2 | Tool call succeeded; hidden field choice found; final export endpoint received no request |

The DataTables live test used the explicit per-run `respect_robots=false` option because the demo's robots rules block its script assets. The engine default remains true. The default-policy attempt reported incomplete discovery. Salary was verified as an available column choice, not claimed as an extracted dataset column.

Obscura was tried first. Its capability probe did not support this governed browser workflow, so these live checks used Chromium. No existing logged-in browser context or Tableau runtime handle was reused.

### California remains a specific limitation

The nine extra-field proofs above are from the published default Employer state. **The California statewide runs did not complete verification.** Interactive state changes timed out at 45 and 120 seconds, and the parameter-at-load attempt failed initialization. A browser-fallback validation bug uncovered by the longer timeout was fixed and tested. No California success or statewide completeness is claimed. The California JSON example is a configured bounded attempt, not a passed collection recipe.

Tableau can still refuse underlying/logical table reads even when source fields are advertised. This implementation records that restriction. The new filter-domain path does not require claiming underlying-reader permission.

## Verification and preservation

- **137 distinct relevant tests passed** across the regression and focused runs. The 110-test existing regression passed; after final Tableau initialization and field-choice changes, 71 focused tests passed. The longer-timeout browser fallback test also passed. The complete 2,000-plus-test project suite was not rerun for this change.
- Ruff passed. The installed environment contains 151 compatible packages; only this project's version changed from a60 to a61.
- **37,529 v2 files and 136 compatibility copies matched their existing integrity baseline.**
- Successful Employer CLI shutdown logged Playwright `TargetClosedError` task warnings after the completed report. Both verified passes recorded empty cleanup issues and complete metadata evidence; these warnings remain in the test log.

“No dataset download” means no CSV/XLSX/dataset export or bulk collection. The browser still receives normal page payloads, bounded reader/viewer previews and relevant-domain responses. Only metadata, field contracts, access recipes and evidence hashes are retained in the final discovery outputs.

## Use

```sh
.venv/bin/magic-scraper discover-access \
  'https://tableau-ext.mt.gov/t/DOA/views/FindAnEmployerW3P/FindAnEmployer' \
  --out runs/new-access-map
```

For a larger budget or parameter state, use `--spec` with `examples/access-discovery.json` or `examples/access-discovery-california.json` in the v3 project. The MCP tool is `discover_access_paths(request, output_dir)`. `discover_dialogs`, `probe_enrichment` and `verify_fresh` default to true. `max_identity_samples`, `max_enrichment_fields`, `max_dialog_variants`, request/time/byte limits and `follow_links` keep exploration bounded.

## Sources

The parameter-at-load implementation follows [Tableau's parameter embedding documentation](https://help.tableau.com/current/api/embedding_api/en-us/docs/embedding_api_parameters.html). The generic live comparison uses the [official DataTables column-visibility example](https://datatables.net/examples/buttons/column_visibility/restore.html).
