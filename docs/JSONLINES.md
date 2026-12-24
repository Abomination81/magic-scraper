# Acquired JSON Lines and manifest references

V3 a39 reads verified acquired JSONL/NDJSON files without rounding their numbers or losing their original physical lines. The same reader serves HTTP downloads, pinned Hub files, native/browser-generated exports and archive members. V2 remains unchanged.

## Run

```sh
.venv/bin/magic-scraper extract-jsonlines --spec examples/jsonlines-files.json --out runs/jsonlines
.venv/bin/magic-scraper acquire-site --spec examples/acquisition-jsonlines-huggingface.json --out runs/xstream-metadata
```

Set `source_dir` in the direct example to an existing acquired file queue, browser-file source or archive-file source. Raw arbitrary paths are not acquired sources. MCP exposes `extract_jsonlines_files(request, output_dir)`; automatic acquisition uses `acquire_discovered_resources` with the optional `jsonlines` policy. Omitting the policy preserves earlier acquisition contracts.

Default recognition covers `.jsonl`, `.ndjson` and recognized line-delimited MIME types, including extensionless responses. Explicit non-default `include` patterns declare JSONL stored under another name, such as `eval_relative.json`. Ordinary multiline JSON documents, JSON arrays of records and compressed `.jsonl.gz` need separate adapters. A root array on one physical line is one JSON record.

## Faithful records

`records.jsonl` contains each JSON value with:

- `raw_line`: exact original UTF-8 line, preserving spaces, CRLF, optional first-line BOM and a missing final newline.
- `_source`: acquired file identity, physical line number, byte start/end, original-line SHA-256 and kind.
- `record`: the parsed value with lossless numeric representation.
- `number_tokens`: original JSON Pointer, numeric lexeme and representation choice.
- `file_references`: observed archive-member matches and unresolved evidence.

Integers within ±(2^53−1) remain native integers, except negative zero. Decimals, exponents, larger integers and `-0` use `{"$number":"original token"}`. Thus `1.2300`, `1e400` and `9007199254740993` retain their original text. Objects from the input containing `$number` or `$object` are escaped as `{"$object":[["key",value],...]}`; a literal object cannot collide with a numeric tag. Number-token pointers refer to the original JSON structure. This representation preserves lexical distinctions: numeric `1`, `1.0` and `1e0` need not reconcile identically. Generic projections address the emitted representation.

Strings, arrays, objects, booleans, null and numeric roots are supported. UTF-8 is required. Duplicate keys, nonfinite JSON literals, invalid UTF-8, unpaired Unicode surrogates and malformed lines are rejected. Defaults reject BOM and blank lines; `bom: "allow"` permits a first-line BOM, and `blank_lines: "preserve"` retains blank physical lines in `lines.jsonl` without counting them as JSON records. `require_records: false` permits a successfully acquired file containing only permitted blanks. A final line without LF is accepted; this is an explicit leniency beyond the NDJSON serialization convention. JSON whitespace, including CR outside strings, follows the JSON parser.

A malformed line stops that source after committing its preceding good lines. Other sources can still be processed. No salvage/skip-malformed mode is provided. The report remains partial and names the reason.

## Manifest references

Default fields are `/file`, `/path`, `/filename`, `/audio_filepath`, `/audio_path`, `/video_path` and `/image_path`. Configure `manifest_fields` with JSON Pointers; values may be strings or lists. For archive-member sources, `manifest_base: "auto"` tries both archive-root and manifest-directory interpretations. A unique observed member is required. Use `archive_root` or `record_directory` when the producer's convention is known.

Resolution uses an indexed copy of the verified archive inventory. It never reads arbitrary filesystem paths. Relative `..` is permitted only when the candidate remains inside the archive namespace. Absolute paths, schemes, backslashes, NULs and paths escaping that namespace remain unresolved. Names are not percent-decoded. Duplicate manifest payloads retain each archive/name context.

Optional `manifest_bytes_field` and `manifest_sha256_field` specify declared integrity fields. No unrelated `bytes` or `sha` field is assumed. Missing, ambiguous, unacquired, unsafe, wrong-type and mismatched targets retain reasons and candidates. `require_manifest_matches: true` makes unresolved references a partial result. A standalone manifest has no archive inventory; local-looking paths remain record data and do not trigger external reads.

`member-links.jsonl` flattens references with source line provenance. Automatic acquisition exports `file-links.jsonl`, using file hashes and observed member identities rather than fabricated HTTP URLs. Resolved references associate existing enabled reader jobs and preserve their include/exclude policy. They do not override selection or create one extraction job per row. Real HTTP string values can enter the normal scoped discovery frontier; object keys and numeric representation markers cannot.

## Checkpoints, bounds and reconciliation

Physical lines commit with their cursor and hash chain in SQLite transactions. Resume verifies acquired source hashes and inventories, then checks every committed transformation and reference against original bytes and the observed member index. Interrupted uncommitted batches restart; committed lines remain stable. Parser/selection policy changes require a new output directory. Execution ceilings and batch size may increase for resume.

Bounds cover input/output bytes, source count, physical line bytes, nesting, tokens, token bytes, record bytes, batch bytes/lines, reference counts, index size and runtime. Structural checks happen before JSON materialization. Lookups batch indexed candidate pairs rather than scanning every member for every row. SQLite, exports, native allocations and filesystem overhead mean these are logical limits, not hard RSS/disk quotas. Completion/replay validation has its own time allowance and can reread full acquired sources.

Outputs include `records.jsonl`, `lines.jsonl`, `member-links.jsonl`, source/association/stream catalogs, `report.json` and `jsonlines.sqlite3`. Dataset reconciliation auto-detects this checkpoint or accepts `kind: "jsonlines"`; it verifies row transformations, chains, complete byte positions, indexed references, companion catalogs and their receipts. Plain external JSONL files continue to use the separate `kind: "jsonl"` input. Local hashes detect drift; they are not external authenticity attestations.

Public coverage is bounded: the Sinabis trial checks one acquired shard's 6,000 manifest rows and workbook references. The X-Stream example selects only its 628-row evaluation metadata file at a pinned commit; its video shards are not downloaded. Neither result establishes whole-corpus or whole-site completeness.

Since a43, ordinary JSON documents and arrays use the separate [JSON document reader](JSON-DOCUMENTS.md). Existing JSONL policies and physical-line checkpoints remain unchanged. Duplicate TAR member names remain explicit ambiguous manifest matches.
