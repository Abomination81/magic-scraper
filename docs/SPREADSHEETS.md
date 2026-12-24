# Acquire faithful spreadsheet cells

V3 a37 extracts sparse OOXML worksheet cells from verified XLSX/XLSM/XLTX/XLTM downloads. It preserves cell coordinates, original value text, shared and inline strings, formula expressions and attributes, cached-value presence, styles and number formats. Hidden sheets, rows and columns are included. Original archive bytes and every package part's hash remain available.

This is a cell inventory with metadata. It does not guess table headers, evaluate formulas, refresh external connections or reproduce Excel's rendered appearance. XLS/XLSB/ODS require separate adapters. A38's [archive adapter](ARCHIVES.md) opens outer ZIPs containing multiple workbooks and passes selected acquired members to this reader.

## Automatic acquisition

Enable `spreadsheet` in a new acquisition request:

```json
{
  "discovery": {
    "url": "https://raw.githubusercontent.com/tafia/calamine/master/tests/EMSI_JobChange_UK.xlsx",
    "max_depth": 0,
    "conventional_documents": false,
    "recover_links": false
  },
  "spreadsheet": {"max_cells_per_run": 1000000},
  "follow_record_links": false
}
```

```sh
.venv/bin/magic-scraper acquire-site --spec examples/acquisition-spreadsheet.json --out runs/workbook
```

The optional policy routes verified file queues, Hub files and browser exports. Browser jobs must enable `capture_browser_files`. A saved filename, URL filename when unnamed, or supported observed MIME type identifies candidate files; the reader still validates the package. Binary Office MIME types are not XML sitemaps. The policy defaults to off and serializes away when omitted, preserving old acquisition identities. Enabling it changes workflow identity, so choose a new directory. It conflicts with `download_files: false`.

The example follows repository `master`; the verification receipt records the actual Git blob and downloaded SHA-256. Completed reuse checks local evidence, not remote freshness.

## Extract existing acquired sources

Set `source_dir` in `examples/spreadsheet-files.json` to a completed V3 file queue, the `downloads/` child of a Hub/attachment job, or a browser capture source. For an automatic workflow, `jobs.jsonl` identifies the file job's directory.

```sh
.venv/bin/magic-scraper extract-spreadsheets --spec examples/spreadsheet-files.json --out runs/workbook-cells
```

MCP exposes `extract_spreadsheet_files(request, output_dir)`. Standalone extraction makes no network requests. The source directory must contain verified acquisition receipts; it is not an arbitrary folder of workbooks.

File selection uses case-sensitive association-name patterns, falling back to URL filenames when an association has no name. `sheets` and `exclude_sheets` select worksheet names using the same pattern rules; the default includes every worksheet regardless of visibility. Nonworksheet sheets remain in the package inventory with explicit coverage. Selection changes require a new extraction directory.

## Records and meaning

`records.jsonl` contains one record per explicit worksheet cell, including styled blank cells. Absent cells are not synthesized. Each envelope carries the acquired file ID, source item ordinal, worksheet part and one-based sheet ordinal. The record contains the effective cell address, row and column, original address attribute, source type, original XML node, value and format metadata.

- Numeric values remain their source strings, such as `"8.00"`; formatting code `"00000"` is separate. No float conversion loses precision.
- Shared strings are resolved through an indexed SQLite component table. Rich-text runs remain in the component catalog; phonetic annotations remain metadata and are excluded from the primary text value.
- Inline strings retain their XML and resolved text. An empty string differs from an absent cell value.
- Formula XML retains expression text and attributes, including shared/array formula identifiers and ranges. The `<v>` element is recorded separately as present or absent, with its original text. Missing `<v>`, empty `<v/>` and a real cached value remain distinct. Caches may be stale; no calculation occurs. Shared formulas are not expanded into inferred expressions.
- Boolean, error and ISO-date values keep their source type and text. Serial dates retain raw numbers; workbook properties preserve the 1900/1904 date-system setting. Built-in number formats retain their IDs; custom formats also expose their format codes. This is not a format renderer.
- Hidden sheets, row/column attributes, merged ranges, links, named ranges and other worksheet metadata remain inspectable. Cell visibility is not flattened into one inferred flag.

`metadata.jsonl` contains package part hashes and sizes, content types, workbook XML, relationships, shared strings, styles, sheet metadata and observed cell extents. It preserves external relationship targets without refreshing them. Charts, images, pivots, macros and unsupported parts remain in the original acquired archive and its part inventory; their semantic contents are not claimed as fully extracted. Macros never execute.

`items.jsonl` is the full ordered cell/metadata sequence. `sources.jsonl` and `associations.jsonl` retain acquisition lineage. `spreadsheet.sqlite3` is the durable checkpoint; `report.json` states cells, items, completion and unresolved reasons. `rows` in the report is an alias for cell count, not worksheet row count. The existing `reconcile` command recognizes these directories, validates checkpoint/catalog evidence and compares unwrapped cell records or explicit field projections.

## Integrity and resume

Archive inventory verifies each retained part's expanded size, CRC through the ZIP reader and SHA-256. The central-directory read is bounded before ordinary entry inspection. Duplicate/ambiguous names, traversal paths, symlink entries, encrypted members and unsupported compression are rejected. Stored and deflated entries are supported. A forced ZIP64 member and archive comment are tested; this is not a universal ZIP-conformance claim.

XML is fed in bounded chunks. DTDs, entities and external entity resolution are rejected. Depth, incomplete tokens/attributes and captured element sizes are limited. Real sparse cell coordinates determine coverage independently of worksheet dimension hints. Extension namespaces are retained as metadata rather than mistaken for ordinary worksheet cells.

Items and their cursor/hash chain commit in SQLite batches. A killed process retains committed batches. Resume validates the source and checkpoint, then replays all committed items against the acquired archive, including completed files. It rejects altered source bytes, parser selection, cell values and component metadata. Duplicate cell/component identities are rejected by indexed constraints. A failed file preserves its earlier committed batches.

Raise resource limits or change execution batch size in the same directory to resume a budget stop. Resume is linear replay; compressed offsets are not treated as reliable cell boundaries. Completed acquisition can reuse its verified child result without rerunning extraction. Local integrity does not establish signed authenticity or prove an upstream export included every business record.

## Limits

Limits cover files/input bytes, archive entries, central-directory reads, declared and read expanded bytes, per-part/XML bytes, XML depth/token/element sizes, cells/items per run, component lookup batches, metadata/record bytes and time. Shared strings/styles use indexed bulk queries rather than one query per cell. Lower `batch_items` if a collection of large strings hits `component_batch_byte_budget`.

These are logical limits. ZIP/Expat native allocations, SQLite caches/WAL, JSONL exports and filesystem overhead are additional. A single XML parse call is not preemptible by the Python timer. The central-directory byte limit constrains an allocation, while entry-count validation follows ZIP construction; no hard process-RSS or disk sandbox is claimed. Output-byte accounting counts logical checkpoint items once, although the derived catalogs repeat that data. Source validation and extraction have separate time budgets.

References: [Microsoft formula semantics](https://learn.microsoft.com/en-us/office/open-xml/spreadsheet/working-with-formulas), [shared strings](https://learn.microsoft.com/en-us/office/open-xml/spreadsheet/working-with-the-shared-string-table), and [Calamine's public fixtures](https://github.com/tafia/calamine/tree/master/tests). See the a37 build report for exact verification scope.
