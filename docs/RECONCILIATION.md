# Compare collected datasets

`reconcile` compares a reference collection with another collection, a partition batch, or a JSONL file. It compares exact record contents **and occurrence counts**. A matching row count alone is insufficient: a missing record and an extra record can cancel out.

The comparison is local. It does not fetch new data, delete duplicates, or repair the source. Its results provide evidence for choosing subsequent acquisition jobs.

## Run and resume

Edit the paths in [the example](../examples/reconcile-datasets.json), then run from the project directory:

```sh
.venv/bin/magic-scraper reconcile \
  --spec examples/reconcile-datasets.json \
  --max-rows-per-run 1000 --out runs/comparison
.venv/bin/magic-scraper reconcile \
  --spec examples/reconcile-datasets.json --out runs/comparison
```

Paths inside the spec resolve against the process working directory, not the spec's directory. Use absolute paths when calling MCP. The output must be separate from both inputs. The MCP equivalent is `reconcile_datasets(request, output_dir)` with the same typed request fields.

The first command deliberately stops after 1,000 newly indexed occurrences across both inputs. Repeat with a higher budget to resume. Committed chunks and their cursors are atomic. Every invocation checks both full input files and their managed checkpoints before resuming. A completed comparison indexes no new rows but still validates inputs and regenerates its report.

Changing input contents, source checkpoint evidence, paths, projections, identity fields, or acceptance policy requires a new comparison directory. A detected source generation change remains explicit; restoring the old file does not silently restart that generation. Budget changes can reuse the directory. A busy source or comparison lock returns `busy`.

## Inputs and projections

`reference` and `candidate` each accept:

| Field | Contract |
|---|---|
| `path` | Managed collection/batch directory or JSONL filename. |
| `kind` | `auto` (default), `collection`, `batch`, or `jsonl`. |
| `record_path` | JSON Pointer selecting a record subtree. `""` means the whole unwrapped record. |
| `fields` | Optional map from output field names to pointers within the selected subtree. |
| `allow_missing_fields` | Default false; otherwise absent projected fields remain absent. |
| `expected_sha256`, `expected_rows` | Optional independent expectations for the original JSONL bytes and row count. |

Managed batches are unwrapped from `record`, retaining partition/row provenance. Recognized managed Tableau records default to `/values`, avoiding display aliases and reader positions in a native-data comparison. Generic records default to their whole contents. Raw JSONL has no automatic Tableau or batch interpretation; specify its wrapper path explicitly. `record_path` is applied after managed-batch unwrapping, and `fields` is applied after `record_path`.

To compare different field names, give each side a projection, for example:

```json
{
  "reference": {
    "path": "runs/reference",
    "fields": {"id": "/customer_id", "name": "/customer_name"}
  },
  "candidate": {
    "path": "runs/candidate",
    "fields": {"id": "/id", "name": "/name"}
  },
  "identity_paths": ["/id"],
  "require_unique_identities": true
}
```

Omitted fields are outside this comparison. Missing required projection paths fail explicitly. JSON object key order is ignored; array order, JSON value types, missing fields, nulls, and occurrence counts matter. `1`, `1.0`, `"1"`, and `true` are distinct. Duplicate JSON keys and nonfinite numbers are rejected. No fuzzy matching or numeric tolerance is applied.

## Identities and acceptance

Identity pointers are optional and refer to the final projected record. Multiple pointers form a composite identity. Values must be nonblank scalar strings, numbers, or booleans. Missing/null/container values prevent acceptance when identity pointers are configured.

A repeated identity is a group, not permission to discard rows. Reports distinguish repeated occurrences from groups containing different record variants. Field differences are paired only when both inputs contain exactly one row for that identity. Duplicate identities produce variant/count evidence without guessing which rows correspond.

`require_unique_identities` defaults to false. Enable it only for a source identifier expected to be unique. The live Montana comparison found 3,028 business-name groups with distinct row contents. Business name alone is unsuitable as a unique business key.

| Result or policy | Meaning |
|---|---|
| `status: complete` | Both inputs were fully compared and all requested difference details fit the output budget. Differences can still exist. |
| `accepted: true` | All configured checks passed. This is the field to use for an automated gate. |
| `relation: equal` | Default: every reference occurrence and candidate occurrence must match. |
| `relation: contains_reference` | Every reference occurrence must appear in the candidate; additional records/occurrences are allowed. Uniqueness, if requested, still applies. |
| `require_complete_sources: true` | Default: both managed sources must report completed acquisition consistent with their checkpoints. |
| Raw JSONL | Completion is unknown. Set `require_complete_sources: false` explicitly for an artifact-only comparison. |
| `partial` | Index work, source-change resolution, or complete difference exports remain outstanding. |

CLI exit code is 0 only for acceptance, 2 for a reported nonaccepted result, and 3 for invalid input/local setup errors. Inspect `checks`, `reason`, and `phase` rather than treating `complete` as equality. Equal partial downloads do not pass the default source-completion gate.

Acceptance describes the selected artifacts and projections. It does not establish every website record, a transactional source snapshot, independently verified business identity, or source accuracy. Local hashes detect inconsistent artifacts; they are not signatures from the publisher.

## Artifacts and bounds

- `reconciliation.json`: checks, summary, input hashes/evidence, progress, metrics, and artifact receipts.
- `occurrence-differences.jsonl`: full projected content and count differences, with up to five locations per input/content group.
- `identity-differences.jsonl`: changed or repeated identity groups and their content variants.
- `field-differences.jsonl`: exact field paths for unambiguous one-to-one identities, including presence information.
- `reconcile.sqlite3`: every indexed occurrence and its source location; content/identity values are stored once per fingerprint.
- `reconcile-plan.json`: bound comparison contract; `source-change.json` appears when the input generation changes.

Source datasets are retained. Comparison files use private permissions on Unix and contain original source values; they are not encrypted. Temporary SQLite aggregation may require additional disk space. Input files and known checkpoint artifacts cannot be symlinks.

Defaults are 20 GiB per input, 2 MB per raw/projected record, 20 GiB of combined projected contents, one million newly indexed rows per invocation, 600 seconds of indexing, 600 seconds per input's validation scan, and 1 GiB of combined difference exports. CLI flags use hyphenated names such as `--max-record-bytes`; the spec uses `max_record_bytes`. There is no hidden preview cap on saved difference rows.

Validation, saved-prefix replay, SQLite integrity checks, SQL aggregation, and exports are not a total wall-clock deadline. Database preparation is outside the scan timer; a single record or SQLite operation can also outlast a timer check. Full-file revalidation makes resume safer but costs a full read. These are local processing bounds, not a constant-time resume guarantee.

If detail exports exceed their shared byte budget, receipts mark them truncated and acceptance remains false. Increase `max_output_bytes` and rerun to regenerate complete details without reindexing. A large identity group can produce many variant rows even when both datasets are equal. No acquisition repair scheduler or distributed comparison worker is included in this release.
