# Verified TAR extraction

V3 a42 extracts acquired TAR files into durable, content-addressed originals. HTTP, Hugging Face, native browser and nested archive sources share the existing archive catalog. Enable `archive.tar` explicitly in a new acquisition workflow; previous ZIP/gzip policies retain their saved identities.

```json
{
  "discovery": {"url": "https://example.test/exports"},
  "archive": {"tar": {}, "gzip": {}, "nested_depth": 2},
  "jsonlines": {}
}
```

This configuration can follow `.tar.gz` or `.tgz` through gzip → TAR → JSONL. The outer gzip layer consumes one nesting level. Shared `members` patterns apply at each level: if restricting selection, include the intermediate `*.tar` as well as desired final members. Defaults select all members. A configured reader is required to turn a derived file into records.

The [pinned Hub example](../examples/acquisition-tar-huggingface.json) downloads only `train.tar` from `severo/doc-image-webdataset` at commit `4ec9913f53a07b4be90826b34b5b836998781baa`. The verified 245,760-byte container has one directory and eight regular files: four JPEGs and four JSON documents. Their JSON is pretty-printed over multiple lines; this example preserves originals rather than treating them as JSONL. No model weights or larger media corpus are acquired.

## Direct extraction

For an existing completed file queue, browser-file source or archive source:

```json
{"source_dir": "runs/downloads", "include": ["*.tar"], "tar": {}}
```

```sh
.venv/bin/magic-scraper extract-archives --spec tar-request.json --out runs/tar-files
```

MCP uses `extract_archive_files` or `acquire_discovered_resources` with the same policy. No tool or dependency was added. Observed `.tar` names, TAR MIME types and USTAR magic identify containers when TAR is enabled. Gzip classification takes precedence for compressed streams. Original names remain metadata; only content hashes become payload filenames.

## Verification and formats

Before accepting member inventory, V3 scans the entire original in bounded chunks. It checks each 512-byte header checksum, effective member sizes, payload boundaries, padding, two zero terminator blocks and an aligned all-zero tail. Every byte contributes to the original SHA-256. A corrupt tail cannot expose an accepted prefix. TAR header checksums do not check payload content; separate source and member hashes supply consistency evidence.

USTAR, GNU long names/links and PAX local/global metadata are supported within explicit limits. PAX path and size affect framing; unknown values remain raw hexadecimal metadata. Empty PAX values remain deletion markers. Deleting a required path or size is explicitly unsupported, rather than falling back to an unrelated header field. Conflicting GNU/local PAX names and malformed extension records fail explicitly. Default text encoding is UTF-8; `name_encoding: "latin-1"` is available for declared legacy names. PAX `hdrcharset` controls supported textual extension interpretation.

Duplicate effective names are preserved as distinct member ordinals by default; use `duplicate_names: "reject"` for a strict unique-name contract. Identical bytes share storage while parent/member associations remain distinct. Directories are inventory metadata. Selected hardlinks, symlinks, devices, FIFOs and unknown member types produce explicit failures; no filesystem links or devices are created. Excluded special entries remain skipped evidence. Sparse formats fail explicitly because their logical reconstruction is not implemented.

Member receipts retain raw headers/extensions, effective names/sizes, physical offsets, payload/padding hashes and container totals. Other PAX attributes are retained as metadata, not applied to filesystem ownership or timestamps. An indexed temporary SQLite inventory avoids holding all members in a Python list. It is discarded after each run or crash; the original supplies the next scan.

## Limits and resume

Existing archive controls bound total members, selected member size, output, inventory metadata and cooperative elapsed time. TAR adds physical-header count, extension bytes, consecutive extensions, PAX fields, zero tail, scan work and temporary index size. Defaults include 200,000 headers, 1 MiB per extension, 16 MiB total extensions, 1,000 pending extensions, 10,000 PAX fields, 1 MiB tail, 512 MiB index and 100 GiB scan work per run. Metadata serialization can hit the existing archive bound before a raw extension-byte ceiling. These are logical work/storage bounds, not a whole-process memory or disk quota.

`require_zero_member_padding` defaults to true; setting false records a different semantic contract while retaining actual padding hashes. Missing terminators and nonzero tails remain errors. Whole source verification still requires scanning large containers, even for a narrow member selection.

Committed member payloads survive an interrupted run. Resume scans and verifies the original again, replays the saved inventory, then extracts unfinished members. Raising resource limits preserves identity; changing duplicate, encoding, padding, selection or nesting policy requires a new output directory. Completed scan replay is counted separately in `tar_scan_bytes_replayed_this_run`; new scans appear in `tar_bytes_scanned_this_run`. Validation still consumes CPU/time. Retry of unchanged malformed bytes cannot repair them.

## Measured behavior and remaining scope

The browser-to-native-download fixture follows a signed-in popup and hidden menu through a real 429 retry into a two-member gzip, PAX TAR and 10,003 exact JSONL records. A 226-row prefix survives resume. The public sample's eight payloads match standard-library TAR extraction byte for byte, and the system `tar` inventory agrees. CLI member-budget stop/resume/reuse preserves all eight files. Completed workflows reuse without network requests.

The public fixture's four image/JSON pairs are interleaved. Since a43, the separate [JSON reader](JSON-DOCUMENTS.md) parses ordinary documents and declared arrays. Production does not yet group nonadjacent WebDataset samples. Integrity receipts establish consistency with acquired bytes, not authenticity against replacement of the entire local evidence chain.
