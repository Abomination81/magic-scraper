# Extract acquired Parquet datasets

V3 a16 converts completed file downloads into resumable JSONL records and a binary archive. It reads every row and column of selected Parquet files, retains Arrow schemas, and records each row's acquired file, row group, and position. No dataset scripts or repository code run.

Install the optional reader in the v3 environment:

```sh
uv pip install --python .venv/bin/python -e '.[parquet]'
.venv/bin/magic-scraper extract-parquet --spec examples/parquet-mnist.json --out runs/mnist-records
```

MCP exposes `extract_parquet_files(request, output_dir)`. Repeat the same output directory to resume. The source must be a completed v3 file queue. For a Hub repository or ArcGIS attachment job, use its `downloads/` directory:

```json
{
  "source_dir": "runs/mnist/downloads",
  "include": ["*.parquet"],
  "exclude": [],
  "batch_rows": 256,
  "max_rows_per_run": 1000000,
  "max_output_bytes": 107374182400
}
```

Selection considers every source association, including alternative names for a shared URL. Include/exclude patterns use case-sensitive Python `fnmatchcase` over those names (`*` also matches `/`). A file qualifies if an association passes the patterns and either a qualifying name ends in `.parquet` or the content begins with `PAR1`. All file associations remain in the output catalog, including excluded files. Extraction reads each unique acquired URL once; it does not duplicate rows for repeated associations. Files at different URLs remain separate sources even if their bytes match.

## Integrity and completion

The source file queue is locked and opened read-only. Its task contracts, association ordinals, catalog hashes, completed download receipts, payload sizes, local SHA-256, and any expected payload hashes must agree. Its profiles are not opened and no network request is made. Source completeness remains whatever the acquisition established; finding 100 rows in a file does not prove an upstream export contained every business record.

The extractor inventories each selected file's Arrow schema and row groups. It checks the Parquet envelope, bounds footer metadata and advertised uncompressed row-group bytes, disables Arrow extension decoding, and enables page-checksum verification where the file supplies checksums. Duplicate field names and unsupported types fail explicitly. Encrypted Parquet is unsupported.

Rows, binary indexes, and row-group cursors commit together in SQLite. Binary bytes are flushed before the database commit. A killed process can leave an uncommitted archive suffix; resume validates every committed segment, then removes that suffix. Previously committed rows are never discarded. Each row group must exhaust its reader and match the footer count before completion. A row budget can stop within a batch or row group. Time/output errors can roll back the current batch, preserving earlier batches.

Resume checks source hashes, source/selection identity, file identity/size/timestamps, schema/group metadata, record hashes, contiguous positions, group hash chains, and every committed binary segment. Changed source files, even an identical replacement with different file identity/timestamps, require a new extraction directory. Completed reuse still performs these local checks. Checkpoints detect corruption; they are not signed attestations against a party able to rewrite all local evidence.

## Records, types, and binary data

`records.jsonl` contains envelopes such as:

```json
{
  "_source": {"file": "<file-task-id>", "row_group": 0, "row_in_group": 1, "row_in_file": 1},
  "record": {"label": 7, "image": {"bytes": {"$binary": {"sha256": "<hash>", "offset": 0, "bytes": 284}}, "path": "00000.png"}}
}
```

Row groups are zero-based; row positions are one-based. `sources.jsonl` maps the file ID to its acquisition URL, original name, provenance, SHA-256, row-group metadata, and base64-encoded Arrow IPC schema. `associations.jsonl` retains the complete acquisition association catalog. These distinguish selected rows from the source relationships that led to them.

JSON-native scalars, lists and structs retain their structure. Additional representations are schema-aware:

| Arrow value | JSON representation |
|---|---|
| Binary | `$binary` reference to an exact byte range in `blobs.bin`, with SHA-256 and length. |
| Decimal | `{"$decimal":"123.456"}` preserves precision and scale in its text. |
| Timestamp/date/time/duration | `$temporal` with the Arrow type and underlying integer value, preserving nanosecond precision and timezone metadata. |
| Map | `$map` list of key/value pairs, preserving order and duplicate keys. |
| NaN or infinity | `$float` string `nan`, `inf`, or `-inf`; NaN payload bits are not represented. |
| Dictionary | Decoded value; the original schema and Parquet bytes retain the physical encoding evidence. |

The Arrow schema disambiguates these markers from ordinary source structs with similarly named fields. JSON integers can exceed JavaScript's exact numeric range; use a reader that preserves them. Original Parquet files remain the authoritative physical representation.

Binary payloads are deduplicated by content SHA-256 and stored in one `blobs.bin` file. `blobs.jsonl` lists each unique offset/length/hash. This avoids one filesystem entry per image and avoids base64 expansion. To save one referenced image or other payload:

```python
from pathlib import Path
import hashlib

ref = record["image"]["bytes"]["$binary"]
with Path("runs/mnist-records/blobs.bin").open("rb") as stream:
    stream.seek(ref["offset"])
    data = stream.read(ref["bytes"])
assert len(data) == ref["bytes"]
assert hashlib.sha256(data).hexdigest() == ref["sha256"]
Path("image.png").write_bytes(data)
```

The extractor preserves embedded bytes; it does not classify images, run OCR, or fetch externally referenced image/audio paths.

## Bounds and artifacts

- `batch_rows`, `max_batch_bytes`, `max_blob_bytes`, and `max_record_bytes` bound working units. Batch byte size is checked **after Arrow allocates it**. Row-group/footer checks and single-threaded reads reduce memory pressure but are not a hard process-memory sandbox.
- `max_files`, `max_groups`, `max_input_bytes`, `max_metadata_bytes`, `max_footer_bytes`, and `max_row_group_bytes` bound input/inventory work.
- `max_rows_per_run` and `max_seconds` bound extraction between native reader operations. A native decode cannot be preempted by the Python timer. Source/checkpoint validation uses `max_validation_seconds`; artifact export is outside the extraction deadline.
- `max_output_bytes` counts committed JSONL record bytes plus unique binary bytes. SQLite, schemas, catalogs, temporary exports and filesystem overhead are additional.

Outputs are `extract.sqlite3`, `records.jsonl`, `sources.jsonl`, `associations.jsonl`, `blobs.bin`, `blobs.jsonl`, and `report.json`. Files are private local plaintext. Source and output locks prevent concurrent v3 mutation; unrelated processes do not honor those locks, so stability checks also apply.

The existing `reconcile` command recognizes extraction directories automatically. It verifies the record checkpoint and binary archive, unwraps `record`, preserves `_source` as comparison provenance, and supports ordinary field projections. Partial extraction fails the default complete-source acceptance requirement. Binary references include archive offsets; when comparing independently ordered extractions, project the content SHA-256 instead of comparing physical offsets.

The live MNIST verification reads 60,000 training and 10,000 test rows from two previously acquired commit-pinned files. A separate Arrow read independently matches every row and every image byte. This is exact file extraction, not OCR or a claim that a generic web export is complete.

Reader references: [Arrow ParquetFile API](https://arrow.apache.org/docs/python/generated/pyarrow.parquet.ParquetFile.html) and [Hugging Face's Parquet loader](https://github.com/huggingface/datasets/blob/main/src/datasets/packaged_modules/parquet/parquet.py). V3 uses the optional PyArrow 26 reader and its own durable checkpoint/encoding layer.
