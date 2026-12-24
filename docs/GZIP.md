# Verified gzip files

V3 a41 can decompress acquired gzip files and send the verified logical bytes to existing JSONL, CSV, spreadsheet, PDF, Parquet or archive readers. Enable `archive.gzip` explicitly in a new workflow; existing ZIP-only requests and saved generations keep their previous behavior.

```json
{
  "discovery": {"url": "https://example.test/exports"},
  "archive": {"gzip": {}},
  "jsonlines": {},
  "delimited": {"header": "first_row", "delimiter": ","}
}
```

Use `examples/acquisition-gzip-huggingface.json` for the pinned NVIDIA HelpSteer2 validation split. The measured workflow acquired 581,833 compressed bytes, verified 2,442,945 logical bytes and extracted 1,038 records. It resumed a 226-record prefix and reused the completed workflow with zero requests. It does not download training data or model weights. Preserve the upstream dataset's terms and attribution when using its content.

For an existing completed download queue, browser-file source or derived archive source:

```json
{"source_dir": "runs/downloads", "include": ["*.jsonl.gz"], "gzip": {}}
```

```sh
.venv/bin/magic-scraper extract-archives --spec gzip-request.json --out runs/decompressed
.venv/bin/magic-scraper extract-jsonlines --spec jsonl-request.json --out runs/records
```

The second request's `source_dir` is `runs/decompressed`. MCP exposes the same policy through `extract_archive_files` and automatic `acquire_discovered_resources`; no additional tool or dependency is required.

## Naming and selection

The observed acquired name loses one `.gz` or `.gzip` suffix; `.tgz` becomes `.tar`. Several physical gzip members produce one logical file through concatenation, even if a record spans member boundaries. Multiple eligible names that imply different logical filenames require an explicit `gzip.logical_name` or a narrower outer `include` selection. An extensionless source identified by gzip magic or MIME also requires a declared name when no observed alias supplies one.

Header filenames and comments remain bounded raw metadata. They never select the output name or become filesystem paths. Logical names must stay within the archive namespace. The derived payload is stored under its SHA-256, with every parent association retained.

`include`/`exclude` select original acquired sources; `members`/`exclude_members` select the single logical filename. Unselected streams still undergo full header, payload, trailer and EOF validation; they create metadata without a payload. Set `require_members: false` only when a valid empty selection is intended.

With gzip enabled, observed gzip magic, names or MIME take precedence over general JSONL selection. Nested archives follow the existing explicit `nested_depth` ceiling. Since a42, enable `archive.tar` and `nested_depth: 2` to parse a gzip-derived `.tar` through the [TAR adapter](TAR.md); otherwise it remains a preserved file.

## Verification and durable output

The decoder reads and returns chunks of at most 65,536 bytes. It validates Deflate completion, reserved header flags, optional header CRC16, every payload CRC32 and every ISIZE modulo 2^32, followed by final EOF. Default policy permits bounded zero padding after a member. Nonzero trailing data, malformed headers, broken trailers and incomplete streams remain explicit failures. ISIZE is never treated as an upfront expanded-size bound.

Output remains provisional in an owned staging file until all members validate. Only then can the member inventory and content-addressed payload be committed. Interrupted stages are discarded on resume; decompression restarts from the verified original source. Completed replay validates the original stream against the saved member metadata and logical hash. A corrupt footer cannot expose a valid row prefix as an accepted downstream source.

The existing [archive artifacts](ARCHIVES.md) include a `format: "gzip"` member. Its `size_basis: "verified_decompression"` distinguishes measured logical bytes from ZIP directory declarations. The gzip receipt retains compressed/logical SHA-256 values, compressed member boundaries, logical member boundaries, header bytes/hash, flags, CRC/ISIZE, padding and metadata totals. JSONL positions refer to the derived logical byte stream, not compressed offsets.

Gzip integrity labels identify header/trailer checks separately from ZIP CRC claims. Identical derived bytes shared by ZIP and gzip use a combined container label in the unique-file catalog, while each association retains its specific format evidence. These checks prove consistency with acquired bytes, not authenticity against replacement of the entire local evidence chain.

## Limits and resume

Existing archive controls bound source/output bytes, expansion, compression ratio, selected-member size, attempts, metadata, inventory and elapsed time. The gzip policy additionally bounds physical members, each header, aggregate member metadata and zero padding. Defaults are 10,000 physical members, 65,536 header bytes, 4,000,000 metadata bytes and 1,048,576 padding bytes. Limits are cooperative logical/work bounds, not an OS-enforced RSS or complete disk quota.

Resource stops end in `_budget` and may resume with larger limits. Semantic changes such as `logical_name`, zero-padding acceptance, selection or nesting require a new output directory. Completed replay records its byte count separately and uses validation time; it does not spend the new-work byte or selected-member-size allowance. Invalid source failures stay recorded until explicit `retry_failed`; retrying unchanged bad bytes cannot repair them.

A 20 MiB logical-stream test measures less than 2 MiB of traced Python allocation during decoding. That bounds this measured path, not every library or process allocation. Large valid streams still consume CPU, disk and replay time, and compressed byte offsets are not arbitrary resume points.
