# Acquired archives and automatic member extraction

V3 a38 opens verified ZIP downloads and turns their selected members into durable acquired files. HTTP downloads, Hugging Face repositories, native browser downloads and generated browser exports use the same archive job. Original containers, member metadata, hashes and parent associations remain available. Existing broken-link recovery, site mapping and API discovery continue to supply the acquisition frontier.

## Automatic acquisition

Enable the optional `archive` policy in a new acquisition spec. Enable `delimited`, `spreadsheet` and `jsonlines` when those formats should become records; PDF and Parquet retain their existing extraction switches.

```json
{
  "discovery": {"url": "https://example.test/downloads/data.zip"},
  "archive": {"nested_depth": 2, "max_members_per_run": 10000},
  "delimited": {"header": "first_row", "delimiter": ","},
  "spreadsheet": {},
  "follow_record_links": true
}
```

`nested_depth` defaults to 1: open the downloaded outer ZIP and preserve nested ZIP members. Set 2 to open one further level. A maximum of 10 is accepted. Nesting and member selection are part of the saved extraction policy; changing them requires a new output directory. Execution ceilings may be raised when resuming.

```sh
.venv/bin/magic-scraper acquire-site --spec examples/acquisition-archive-huggingface.json --out runs/archive-example
```

The public example pins Sinabis revision `bf82d74a7cf3642503945e0ae3e0323206672864`, selects its smallest ZIP (125,164,903 bytes), retains all 6,012 members and extracts 12 named workbooks. The measured run yielded 4,974 cells. It does not parse all 6,000 workbooks or download the other three ZIPs. The upstream card labels the dataset CC-BY-4.0; keep attribution and source provenance with derived data.

Selected completed members are routed to PDF, Parquet, CSV/TSV, XLSX-family, JSONL/NDJSON, configured [JSON documents/arrays](JSON-DOCUMENTS.md) or nested archive jobs. Identical payload bytes share one stored file while every member/parent association remains distinct. Unconfigured formats remain original files and generate explicit extraction issues. Since a39, enabled [JSONL readers](JSONLINES.md) parse manifest records and resolve their declared file paths against observed acquired members, preserving row/member lineage and selection.

Absolute HTTP links extracted from PDF annotations and spreadsheet cell values can return to discovery and API collection. XML namespace/style metadata is excluded from the spreadsheet URL frontier. External spreadsheet relationships remain metadata. Relative PDF links inside browser exports or archives have no proven HTTP base; they are retained with an unresolved-base issue.

## Extract an already acquired archive

Use the directory of a completed file queue, browser-file source or archive source. Arbitrary loose ZIP paths are not accepted as verified source queues.

```json
{
  "source_dir": "runs/downloads",
  "include": ["*.zip"],
  "members": ["*.csv", "*.xlsx", "*.pdf"],
  "exclude_members": [],
  "max_members_per_run": 10000
}
```

```sh
.venv/bin/magic-scraper extract-archives --spec examples/archive-files.json --out runs/unpacked
```

`include`/`exclude` select acquired outer files; `members`/`exclude_members` select normalized member names. Patterns use shell-style matching. Original names are retained separately. A `.zip` filename or observed ZIP MIME identifies containers; XLSX packages are handled by the spreadsheet reader. An explicit outer-file include pattern can select unusually named containers.

The MCP equivalent is `extract_archive_files(request, output_dir)`. The automatic workflow remains `acquire_discovered_resources(request, output_dir)`. CLI exit 0 means accepted, and exit 2 represents a partial result. Inspect the report, raise an execution limit if appropriate, then repeat the same command.

The completed output is itself an acquired-file source. Point `extract-spreadsheets`, `extract-delimited`, `extract-jsonlines`, `extract-parquet` or `extract-documents` at it, with the corresponding selection. Automatic child extraction waits until the selected archive members are complete; a partial archive still retains its good files, but is not accepted as a downstream source.

## Durable state and evidence

| Artifact | Contents |
| --- | --- |
| `archive.sqlite3` | Source identity, member inventory, state and receipts |
| `members.jsonl` | Every member, original name, ordinal, sizes, CRC, compression, flags, selection, status and SHA-256 |
| `files.jsonl` | Unique completed payloads and generated storage locations |
| `associations.jsonl` | One association for each completed selected member |
| `sources.jsonl` | Acquired outer files and their verified receipts |
| `source-associations.jsonl` | Parent download/browser/archive associations |
| `payloads/<sha256>.bin` | Original decompressed member bytes |
| `archive-files.json` | Source adapter marker |
| `report.json` | Counts, acceptance, stop reason, replay and attempt metrics |

Writes stage to owned files, verify CRC/size and SHA-256, flush and atomically rename before committing the member receipt. Interrupted staging files are removed on resume. Existing payloads are verified before reuse. A duplicate payload can fit at the output byte limit without storing a second copy.

Resume verifies input bytes, metadata, checkpoint seals and local output hashes. It also re-inflates completed members against the original container. Completed archives do not consume the new-work archive limit, so later pending archives can progress. Failed member attempts count toward the per-run attempt limit. Terminal failures are retained and skipped unless `retry_failed` is explicitly enabled. Budget stops remain resumable.

These checks establish consistency with acquired bytes. They are not a cryptographic attestation against someone who can replace the complete local evidence chain.

## Bounds and format coverage

Stored, Deflate, BZip2 and LZMA ZIP compression are supported through the standard library. A forced ZIP64 member, Unicode name and archive comment are tested. Opt-in [gzip extraction](GZIP.md) and, since a42, [TAR extraction](TAR.md) produce verified derived files through this catalog. TAR has independent framing, extension limits and integrity labels. 7z, Deflate64 and encrypted ZIPs still need separate adapters. No archive member is executed.

Member names never become filesystem paths. Absolute paths, traversal, backslashes, duplicate aliases and ambiguous names are rejected; symlink, encrypted and unsupported selected members are recorded as failures. Corrupt member compression/CRC can leave other valid members preserved.

Limits cover source files/bytes, archives and member attempts per run, entries per archive, total inventoried entries, logical inventory bytes, central-directory reads, member/declared/expanded/output bytes, compression ratio, metadata size and cooperative time. Source validation has its own time ceiling. Downstream input byte accounting includes immediate ancestor containers plus member payloads. Replays are counted separately from newly expanded bytes and use the validation time limit.

The central-directory read cap precedes ZIP construction; entry count is checked after the library allocates the directory objects. Inventory bounds measure serialized member metadata, not SQLite indexes, WAL, exports or total disk usage. These are logical limits, not hard RSS or OS resource guarantees. Huge valid members may need larger limits, and a partially written member restarts from its beginning; arbitrary compressed byte offsets are not resume cursors.

## Reusable acquisition requests

A38 normalizes numbers only in typed float request fields. It migrates old codec-1 digests only when a bounded set of historical default representations proves equivalence. URL, scope, selection and credential-profile changes remain rejected. Arbitrary captured JSON numbers and booleans keep their original types. Snapshot validation precedes a committed migration.

Save a compact runnable request using Python `AcquisitionRequest.runnable_spec()` or:

```sh
.venv/bin/magic-scraper prepare-acquisition --spec request.json --out reusable-request.json
```

This command makes no network requests and saves with mode 0600. Fully expanded diagnostic objects can mark inherited scope defaults as explicit conflicts; preparation does not remove those conflicts. Start with the original runnable spec.
