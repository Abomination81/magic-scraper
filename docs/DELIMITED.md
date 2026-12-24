# Faithful CSV and TSV extraction

V3 a36 turns acquired CSV/TSV files into resumable positional records. Original files stay intact. Values remain strings, including leading zeros, long identifiers, empty cells and formula-like text. No formulas execute. Duplicate and blank headers are preserved separately rather than used as dictionary keys.

## Automatic acquisition

Enable the optional `delimited` policy in a new acquisition request. This routes named CSV/TSV files from completed HTTP queues, Hub repositories and browser downloads through the same extractor:

```json
{
  "discovery": {
    "url": "https://huggingface.co/datasets/scikit-learn/iris",
    "max_depth": 0,
    "conventional_documents": false,
    "recover_links": false
  },
  "hub": {"include": ["Iris.csv"]},
  "delimited": {"header": "first_row"},
  "follow_record_links": false
}
```

Run `magic-scraper acquire-site --spec examples/acquisition-huggingface-csv.json --out runs/iris`. The Hub adapter pins the source revision and verifies acquired content. Browser jobs must enable `capture_browser_files`; generated blob/data exports and native HTTP downloads then preserve their action/window/profile provenance. Enabling the policy changes acquisition identity, so use a new workflow directory. Omitted policies preserve older checkpoint identities. `download_files: false` conflicts with an enabled delimited policy.

No new dependency is required. XLSX/XLS/XLSB/ODS and ZIP-contained CSV are not handled by this adapter.

## Extract existing acquired files

Set `source_dir` in the example to your completed source directory before running:

```sh
.venv/bin/magic-scraper extract-delimited --spec examples/delimited-iris.json --out runs/iris-records
```

MCP exposes `extract_delimited_files(request, output_dir)`. The request is:

```json
{
  "source_dir": "runs/iris/downloads",
  "include": ["*.csv"],
  "delimiter": ",",
  "encoding": "auto",
  "header": "first_row",
  "batch_rows": 256,
  "max_rows_per_run": 1000000
}
```

Use the completed file queue itself, the `downloads/` child of a Hub/attachment job, or a completed browser capture directory. These are validated acquisition sources, not arbitrary filesystem folders. In automatic workflows, inspect `jobs.jsonl` for the Hub job's actual output directory before a separate extraction.

Selection considers source association names, case-sensitive include/exclude patterns, `.csv`/`.tsv`/`.tab` suffixes and supported CSV/TSV MIME types. An explicit nondefault include pattern can select unnamed text; a successful match does not establish its format. Repeated associations retain their lineage without repeating a shared acquired file's rows.

## Parser decisions and records

`header: "preserve"` is the default: every logical row, including the first, becomes data. Choose `first_row` explicitly to retain the first row as table metadata. There is no header guessing. Ordered `values` and one-based `column_1`, `column_2`, … keys avoid losing duplicate header names:

```json
{
  "_source": {"file": "<source-id>", "row_in_file": 2, "line_start": 2, "line_end": 3},
  "values": ["0007", "café\nsecond line", ""],
  "record": {"column_1": "0007", "column_2": "café\nsecond line", "column_3": ""}
}
```

Logical rows and physical line spans are one-based. Multiline fields retain their line breaks. Blank rows remain empty lists; ragged rows retain their actual width. Missing trailing columns are distinct from present empty strings. Original quoting and bytes remain in the acquired source; JSONL represents parsed values under the saved contract.

Automatic encoding recognizes UTF-8/16/32 BOMs and otherwise uses strict UTF-8. Explicit supported encodings include their endian forms, ASCII, Latin-1 and CP1252. Invalid decoding never uses replacement characters. Delimiters can be comma, tab, semicolon or pipe; quote/escape characters and double-quote handling are explicit identity fields.

Automatic delimiter selection requires exactly one candidate with at least two consistent multi-column sample records. This is a bounded heuristic, not semantic proof. Ambiguous, single-column or insufficient samples remain unresolved until a delimiter is supplied. Change parser settings in a new output directory; an established extraction's parser contract cannot change. Obvious HTML/XML prefixes are rejected during automatic selection. Explicit delimiter selection deliberately bypasses that inference check; it is not a general challenge-page detector.

## Durability and completion

The source's receipts, SHA-256, sizes, association catalog and file identity must agree. Rows and their cursor/hash chain commit together in SQLite batches. A killed process retains committed batches. Malformed records and resource limits preserve valid prior rows; a failed file does not erase another file's completed rows. Report `accepted` is true only when every selected source reaches EOF without unresolved issues.

Resume validates checkpoint structure and replays every committed row against the original source, including completed files. This detects modified values even when their local hashes have been recalculated. Replay is linear in committed input; it is not an arbitrary CSV byte-offset seek. Source, parser or header changes are rejected. Raise resource limits in the same extraction directory to resume a budget stop. Completed reuse is local and makes no network requests; acquisition-level reuse can reuse its already verified child result without calling the extractor again.

`records.jsonl`, `sources.jsonl`, `tables.jsonl`, `associations.jsonl`, `report.json` and `delimited.sqlite3` retain values, observed format/header, source lineage, issues and completion. Output is local plaintext. Checkpoints establish local integrity, not signed source authenticity. Full extraction of a file does not prove that its upstream export included all business records.

The `reconcile` command recognizes delimited extraction directories, validates the checkpoint against the exported records and unwraps `record` for comparisons. Use positional keys in field projections. `_source` remains comparison provenance. Reconciliation validates saved local evidence; standalone extractor reuse additionally replays the original file. Partial sources fail the default complete-source acceptance rule.

## Bounds

Limits cover selected files/input bytes, metadata, logical record characters/bytes, fields, columns, batches, output records, rows per run and time. Validation has its own time budget. Record/field checks occur during text reading; the column bound is checked after parsing a row. Artifact export and SQLite/filesystem overhead are outside the logical record-byte budget. These are not hard RSS, disk or process deadlines. Python's CSV field-size limit is process-global; this adapter serializes and restores its own changes, but cannot govern unrelated libraries changing that global setting.

Tests compare 5,000 versus 50,000 rows with Python allocation tracing, require less than 4 MiB growth and a peak below 16 MiB, and verify exact 10,003-row interruption/resume through an actual MCP popup export. Allocation tracing excludes native SQLite/browser memory. See the a36 build report for final verification and public-source evidence.

Reader reference: [CPython CSV documentation](https://github.com/python/cpython/blob/3.12/Doc/library/csv.rst).
