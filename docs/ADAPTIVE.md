# Adaptive Tableau collection

`harvest-adaptive` chooses categorical partitions from live reader counts and relevant filter domains, verifies the saved contexts, then collects every leaf through the durable batch runner. It can compare the combined rows with a reference download using exact occurrence reconciliation.

## Run

Start with [the example](../examples/adaptive-petroleum.json):

```sh
.venv/bin/magic-scraper harvest-adaptive \
  --spec examples/adaptive-petroleum.json \
  --max-probes-per-run 1 --out runs/adaptive
.venv/bin/magic-scraper harvest-adaptive \
  --spec examples/adaptive-petroleum.json --out runs/adaptive
```

Repeat the second command to resume discovery, verification, or collection. The MCP tool is `harvest_tableau_adaptive(request, output_dir)`. The example fixes Montana/Petroleum County and automatically considers the remaining observed categorical filters. It is a small public demonstration, not a whole-workbook download.

The request includes a normal `recipe` and `collection` options. Use `collection.access_profile` and `collection.profiles_dir` for an existing session. The recipe must identify one Tableau view/worksheet; parameters and filters already in the recipe are preserved. Omit `expected_count`: each generated leaf recipe binds its own observed count.

## How selection works

1. Replay the fixed recipe and current path in a fresh supported browser session. Read the data reader's total and available filter domains.
2. If the selection exceeds `target_rows`, choose the smallest complete relevant categorical domain with at least two usable native values. Ties use field name for reproducibility.
3. Create one child per value, atomically with the parent's observation and decision. Repeat only for children above the target.
4. Revisit every saved context on a second pass. Compare reader metadata, selections, and domain membership. Changed evidence stops the generation.
5. Collect all verified leaves with independent checkpoints and shared remaining request/byte/time budgets. Compare every split's child totals with its parent, and collected leaf metadata with the planned metadata.
6. If supplied, reconcile the completed batch against the reference.

`target_rows` is a preferred job size, not a row limit that truncates data. A leaf without another usable axis, or at `max_depth`, can still be collected in full. Such leaves appear in `oversized_leaves`. The planner minimizes immediate fan-out; it does not estimate balance or guarantee the cheapest partition tree.

Only filters currently set to All and not already fixed/selected are eligible. Existing implicit subsets remain intact. Optional `candidate_filters` restricts the names considered; an unknown name fails explicitly. Parameter values are not automatically enumerated because they can represent overlapping or different datasets. Range, unsupported, empty, truncated, non-string, and single-value domains cannot supply a new categorical split. Their rejection reasons are retained; another eligible axis can be used, or the original oversized leaf remains collectable.

Tableau's `%null%` native filter marker is translated using its observed formatted domain value for the SDK input. Readback must still equal the requested native marker. The live publisher accepted `Null` as input and returned `%null%`; these values are not guessed globally or converted in downloaded source records. Other aliases/native types are not automatically inferred by this feature.

## Reference and identity checks

Add these fields to compare against an independently collected parent selection:

```json
{
  "reference": {"path": "/absolute/path/to/reference-job"},
  "identity_paths": ["/Business Name"],
  "require_unique_identities": false
}
```

Identity pointers refer to native Tableau values, not the outer `values` wrapper. Names are useful comparison groups but are not necessarily unique business IDs. All row occurrences are retained. Set `require_unique_identities` only for a field that should be unique; missing configured identity values always prevent acceptance.

`reference` accepts the [dataset input contract](RECONCILIATION.md), including explicit projections and raw JSONL wrapper paths. `require_complete_reference` defaults to true. Raw JSONL has unknown acquisition completeness; set this flag to false explicitly for an artifact-only reference comparison. Candidate leaf jobs must still complete. Absolute paths are recommended; relative paths resolve against the process working directory.

## Results and recovery

| Result | Meaning |
|---|---|
| `accepted: true` / `complete` | All leaf jobs completed, split totals and planned leaf metadata matched, identity checks passed, and an optional reference comparison passed. |
| `incomplete` | Acquisition finished but a count, metadata, identity, or completed reference comparison failed. All collected rows remain available. |
| `partial` | Discovery, verification, acquisition, reference processing, or source-change resolution remains outstanding. |
| `busy` | Another process holds the adaptive lock. |
| `phase: planned` | Metadata discovery and verification finished; this alone does not mean acquisition finished. |

Count equality can hide a missing record plus an extra record. Filters can also change aggregation. Use an appropriate reference for exact content/multiplicity checks. Even matching reference artifacts do not prove an atomic source snapshot, source accuracy, or all website data.

The directory holds `adaptive.sqlite3`, `plan.json`, `report.json`, the verified `manifest.json`, `batch/` with child checkpoints and combined JSONL, and optional `comparison/` with full differences. `report.json` records each decision, rejected axes, parent/child counts, leaf bindings, outstanding reasons, and artifact paths. `source-change.json` records detected drift. The MCP response omits the full node and comparison-check lists; those are retained on disk.

The plan/profile identity and tree are checked before network work. Source changes require a new directory. Changes to the recipe, preferred size, candidate list, maximum depth, domain/filter inventory bounds, reference policy, or identity semantics also require a new directory. Execution budgets such as `max_nodes`, `max_probes_per_run`, and `max_partitions_per_run` can be raised to resume.

Failed selections retain their evidence. After correcting the underlying cause, set `collection.retry_failed: true` to retry them; this does not erase source-change evidence or Retry-After cooldowns. A repaired profile revision can also make access failures retryable. Completed children are reused and checked locally. Completed reuse does not refresh remote domains or records.

## Budgets and cost

Defaults are a 20,000-row target, depth 5, 2,000 domain values per filter, 100 filters per context, 1,000 tree nodes, 20 probes and 10 collection partitions per invocation, and 90 seconds per probe. Batch defaults supply shared limits of 10,000 requests, 1 GiB of counted response data, 1,800 seconds, ten million collected rows, and 10 GiB of exported record bytes. `collection` supplies the individual browser/reader limits. Optional difference exports default to 1 GiB.

Probe time and requests are deducted before acquisition starts. Browser response bytes are counted after transfer. Full input validation, SQLite checks, batch indexing/exports, and reference comparison can outlast the acquisition deadline. Disk usage includes child datasets and indexes as well as combined output. Profiles and source artifacts are private local plaintext, not encryption.

Fresh sessions and second-pass verification can cost much more than the small output suggests. The build report records live probe/collection costs separately. Automatic retry of every mismatch, alternate-axis repair after a semantically invalid split, distributed workers, and adaptive partition adapters for other platforms remain future work.
