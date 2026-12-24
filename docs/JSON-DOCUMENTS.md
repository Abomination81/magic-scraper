# Faithful JSON documents and declared arrays

V3 a43 extracts ordinary JSON files, including pretty-printed documents, root arrays and arrays at a declared JSON Pointer. It preserves exact numeric tokens, original UTF-8 item slices, byte positions and member lineage. JSONL keeps its physical-line reader and checkpoint format.

```json
{"source_dir": "runs/downloads", "mode": "array_items", "array_pointer": "/data"}
```

```sh
.venv/bin/magic-scraper extract-json --spec json-request.json --out runs/records
```

Use `mode: "document"` for one record containing the complete root value. Use `mode: "array_items"` for one record per selected array element; an empty `array_pointer` selects the root array. `/features` preserves each GeoJSON feature, while `/data` selects a wrapped export. Escaped object keys and array positions follow JSON Pointer syntax. Missing pointers and selected values that are not arrays fail explicitly. V3 does not guess the record array or flatten nested records.

MCP provides `extract_json_files`. Automatic acquisition enables the reader with `jsondocuments`:

```json
{
  "discovery": {"url": "https://example.test/exports"},
  "archive": {"gzip": {}, "tar": {}, "nested_depth": 2},
  "jsondocuments": {"mode": "array_items", "array_pointer": "/data"}
}
```

The same policy applies to selected JSON files in that workflow. Separate workflows can use different document shapes. Enabled container readers take precedence over JSON-file selection. File parsing does not turn every JSON API operation into a download or infer API pagination.

## Runnable public examples

`examples/acquisition-json-documents-huggingface.json` pins the small `severo/doc-image-webdataset` TAR and extracts its four ordinary JSON documents. Eight original JSON/JPEG files remain available. The documents span multiple physical lines. The measured workflow resumed a two-record prefix into four records and reused without network requests.

The pinned Vega example acquires one 100,492-byte JSON array, then extracts 406 records:

```sh
.venv/bin/magic-scraper download-batch examples/vega-json-files.jsonl --out runs/vega-files
.venv/bin/magic-scraper extract-json --spec examples/json-vega-array.json --out runs/vega-records
```

The manifest records the observed hash and commit. Follow upstream attribution and terms when using dataset contents. No parser dependency was added.

## Original bytes and numbers

Each row contains `_source.file`, item ordinal, JSON Pointer, byte start/end, item SHA-256, `raw_json`, normalized `record`, `number_tokens` and observed `file_references`. Offsets refer to the acquired logical file; for gzip/TAR they are not compressed-container offsets. Surrounding whitespace, wrapper metadata and separators remain in the original file, whose hash and full framing receipt are retained. Concatenating item slices does not reconstruct those separators or wrapper bytes.

Numbers use the JSONL representation: safe integers remain integers; decimals, exponents, negative zero and larger integers retain tagged lexical values. Literal objects using reserved representation keys are escaped to distinguish them from numeric tags. UTF-8 and valid Unicode scalar strings are required. Duplicate object keys, nonfinite literals and malformed syntax are rejected. BOM policy defaults to rejection, with an explicit `bom: "allow"` option.

The reader validates the entire document, including unselected wrapper branches and trailing bytes. Large unselected arrays stream without materializing them. Selected items are bounded and parsed independently; wrapper object keys have separate duplicate-detection bounds. An invalid tail can leave committed rows as partial progress, but cannot produce an accepted file. Acquisition publishes new JSON-document record links only after complete source acceptance.

## Durable output and resume

`jsondocuments.sqlite3` stores source seals, item hashes, batch progress, manifest indexes and completed framing receipts. `records.jsonl`, `items.jsonl`, `streams.jsonl`, `sources.jsonl`, `associations.jsonl` and `member-links.jsonl` expose the evidence. Completed framing records original byte count/hash, item/token counts, mode and pointer.

Repeat the command and output directory to resume. Committed prefixes replay against original bytes and references before continuing. Completed runs validate the document again and add zero rows. Changing mode, pointer, selection, BOM or manifest semantics requires a new output directory; resource ceilings and batch size may be raised. Original acquired files must remain available for replay and reconciliation.

The dataset adapter lets existing reconciliation compare JSON records with API, JSONL, CSV and other datasets. It validates original sources and checkpoints rather than accepting re-sealed modified rows. A plain reference file may have unknown collection completeness; matching rows alone do not establish completeness.

## Selection, references and bounds

`.json`, `.geojson`, `application/json` and `application/geo+json` identify acquired files. Explicit include/exclude patterns handle other observed names. Manifest fields resolve only against observed archive members. Duplicate TAR names now remain separate indexed matches and produce `ambiguous_observed_member`; neither JSON-document nor JSONL readers silently choose the last duplicate. Shared payload storage does not erase distinct occurrences.

Defaults include 2,000,000 raw bytes per selected item, 1,000,000 bytes per token, nesting depth 64 including enclosing containers, 100,000 simultaneous wrapper keys, 16 MiB of wrapper key text and 100,000,000 tokens scanned per file. Existing controls bound input, exported records, batches, output, references and cooperative time. Reads are at most 65,536 bytes. Read-ahead and consumed offsets remain distinct.

These are logical/work limits, not OS memory or total disk quotas. One large selected record must fit its item bound. Whole-document validation and prefix replay cost CPU/time; resource-limited validation cannot claim completion. Nonadjacent WebDataset grouping remains separate work, with original media and associations preserved.
