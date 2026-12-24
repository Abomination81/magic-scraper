# Discover dependent Tableau paths

`walk-tableau` selects an ordered sequence of parameters and categorical filters, refreshes each next domain in that context, saves a durable frontier, and rechecks every context before issuing a complete batch manifest. For example, State changes the available Counties, and County changes the available Cities. The runner uses the server's Embedding API and the existing scoped browser transport.

```sh
.venv/bin/magic-scraper walk-tableau \
  --recipe examples/montana-employers.recipe.json \
  --axes examples/montana-idaho-paths.axes.json \
  --max-contexts-per-run 2 --out runs/dependent-paths
# Repeat with a larger budget to continue discovery and its verification pass.
.venv/bin/magic-scraper walk-tableau \
  --recipe examples/montana-employers.recipe.json \
  --axes examples/montana-idaho-paths.axes.json \
  --max-contexts-per-run 40 --max-seconds 900 --out runs/dependent-paths
.venv/bin/magic-scraper harvest-batch \
  runs/dependent-paths/manifest.json --out runs/dependent-records
```

For a slow workbook, pass `--collection-options options.json` with `{"browser":"auto","timeout":30,"max_seconds":120,"max_response_bytes":5000000}` and `--context-seconds 120`. The same options file can provide `access_profile`, `profiles_dir`, `allowed_hosts`, `allow_private`, request/byte bounds, and `retry_failed`. [Sessions](SESSIONS.md) and [batches](BATCHES.md) retain their existing contracts.

The MCP equivalent is `discover_tableau_paths(request, output_dir)`. Its `TableauWalkRequest` contains the recipe, axes, collection options, and traversal budgets. The returned artifact paths include the graph, report, checkpoint, and any emitted manifest. `harvest_collection_batch` executes that manifest separately.

## Ordered axes and native values

Each axis has `kind` (`parameter` or `filter`), `name`, and optional `values`. Omit `values` to traverse every value returned for that context. Supply values to intersect an explicit native-value subset with each observed domain. Matching is exact: Montana exposes `Petroleum`, whereas Idaho exposes `ADAMS COUNTY`. No fuzzy substitution is applied to data selections.

```json
[
  {"kind":"parameter","name":"State","values":["30","16"]},
  {"kind":"filter","name":"County","values":["Petroleum","ADAMS COUNTY"]},
  {"kind":"filter","name":"City"}
]
```

Parameter axes require a finite list. Categorical filters use **Relevant** domains, restricted by preceding selections, instead of the database-wide domain. This distinction is defined by the [Tableau FilterDomainType API](https://help.tableau.com/current/api/embedding_api/en-us/reference/enums/FilterDomainType.html). Domain membership can also depend on fixed filters and published defaults.

Axis selections override the corresponding values in the base recipe. Other explicit base selections remain fixed. The walker resets all categorical axis filters to All before replay, applies fixed selections and the selected prefix in order, then checks every explicit parameter/filter and every unselected axis filter. A selection that silently resets an earlier choice fails. Unselected parameter axes retain the published view's current/default state; the saved observations include that state.

Generated recipes carry an explicit `tableau.selection_order`, so parameter/filter interleaving survives JSON serialization. It must list every explicit selection exactly once. Fixed parameters without an explicit order are sorted by name for stable walk replay; specify the order when fixed selections depend on one another. Existing collection recipes without an order keep the earlier parameter-then-filter behavior and their checkpoint identity. Native parameter aliases are translated by the SDK bridge; categorical values must be supported native strings.

An explicit subset may legitimately have no matching choices in a particular parent context. If a requested value never appears in any visited parent context, the result remains partial with `unmatched_requested_choices`, even after all visited contexts were verified. Correcting an axis or recipe requires a new directory; this preserves the original evidence.

## Checkpoints and completion

Every evaluation starts a fresh browser context and replays the entire ancestor path. Previously observed ancestor states and domain membership must match before a new node commits. Observation hashes and all discovered child nodes commit in one SQLite transaction. An interrupted operation leaves its node pending; repeat the same command to continue.

After discovery, a second pass replays and compares **every** context. It saves separate verification bodies, hashes, and timestamps. Parameter/filter/domain ordering is normalized for comparison; membership, native values, display metadata, and selection state remain significant. A changed context stops the generation with phase `source_changed`, writes `source-change.json`, and withdraws the manifest. Use a new directory to observe a new source generation.

`status: complete` means the selected axes were traversed, every saved context matched on the second pass, and all explicit subset choices were observed somewhere. It does **not** mean all website interfaces or backing records were discovered. Completed local reuse checks saved evidence without accessing the source. A fresh remote observation needs a new directory.

An empty SDK domain is deferred. The [CategoricalFilter API](https://help.tableau.com/current/api/embedding_api/en-us/reference/interfaces/CategoricalFilter.html) documents that unsupported multi-field/table domains can return empty results, so an empty list alone cannot establish exhaustive coverage. Truncated domains likewise do not commit; raise `--max-domain-values` and resume. Duplicate or unsupported native values are rejected.

## Outputs and budgets

| Artifact | Contents |
|---|---|
| `walk.sqlite3`, `walk-plan.json` | Durable frontier, identity, original observations, verification evidence, access state. |
| `report.json` | Full path/domain observations, counts, deferred work, browser evidence. |
| `site-graph.json`, `site-map.html` | Context nodes and the choices linking parent to child. |
| `manifest.json` | Completed, verified leaf recipes ready for batch acquisition. |
| `partial-manifest.json` | Only leaves discovered so far, explicitly marked partial. |
| `source-change.json` | Expected/actual fingerprints and the changed observation, when detected. |

The batch contract binds its full manifest. Finish the walk before acquiring a complete batch. If deliberately using a partial manifest, preserve that exact file and use a separate batch directory for any later manifest. No new records are silently appended under a changed batch definition.

Defaults are 1,000 nodes, 20 context evaluations per invocation, 2,000 saved values per domain, 5,000 requests, 1 GiB of transferred response bodies, 600 seconds per invocation, and 90 seconds per context (also bounded by collection options). Discovery and verification both consume the context budget. A node's complete set of children must fit the node bound before it commits. Increasing a bound preserves recipe identity; changing axes, base recipe, identity paths, or profile identity does not.

Retry-After persists across contexts and invocations. Permission failures gate the affected API route; other public setup resources can still load. `retry_failed` or a repaired profile can clear repair gates, but cannot override a future Retry-After. Profile/recipe changes cannot reuse another account's checkpoint.

Private artifacts may contain all native domain values, including business names or other source content. They remain local plaintext with private file permissions. Browser response bytes are accounted after transfer; the SDK obtains domains before the saved-value bound is applied. Local validation and exports can exceed the acquisition deadline. Source state can change after verification, and no atomic snapshot is established.

This release handles published Tableau worksheets, finite parameter lists, and categorical filters. Range, hierarchical and relative-date filters, stories, automatic axis selection, non-Tableau dependent-domain adapters, adaptive partition strategies, and generic durable UI-frontier replay remain separate work. Every leaf collection still applies its reader, permission, field, and count checks from [TABLEAU.md](TABLEAU.md).
