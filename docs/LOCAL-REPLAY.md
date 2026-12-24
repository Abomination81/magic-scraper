# Verified replay after session expiry

V3 a47 keeps completed API collections, collection batches and file queues usable after their named access profile expires. It verifies the saved data under the original profile identity. Replaying a completed job does not renew its login or claim the remote data is current.

Run the original command against its original output directory. Expired collection profiles select a metadata-only transport: no HTTP client or browser is created. A missing profile, different identity, changed recipe or corrupted checkpoint still fails validation.

```sh
magic-scraper harvest --recipe recipe.json --out runs/saved-collection \
  --profile my-session --profiles-dir .magic-scraper/profiles \
  --max-validation-seconds 600
```

The existing MCP `harvest_api` tool accepts `max_validation_seconds` in its request. `harvest_collection_batch` accepts it in `options.collection`. Increasing this execution limit does not change the dataset identity. The CLI returns exit 3 on a validation error, 2 for an incomplete job and 0 for a complete job.

## What gets checked

Collection replay checks the recipe and access identity, SQLite integrity, contiguous page/record ordinals, committed counts and byte totals, record hashes, duplicate accounting and the existing JSONL export. It recomputes a page's canonical row hash when all original rows are retained. Pages that discarded identical duplicate keys retain their original receipt and use retained-record hashes and count reconciliation; the omitted duplicate payloads cannot be reconstructed independently. Original HTTP response-body hashes remain receipts, not re-fetched source proofs.

ArcGIS, Socrata and Tableau keep their existing inventory, membership, page and adapter validation. A missing JSONL export can be rebuilt from valid committed records. An existing export with different bytes is rejected. Export replacement remains atomic. The existing job/profile locks prevent concurrent writers; metadata-only replay leaves profile bytes unchanged.

The collection validation limit applies to this expired-profile local path, including SQLite progress checks, record validation, adapter loops and export. It is cooperative: a single record, filesystem operation or native call can cross the deadline. It is not a bound on an entire parent batch's indexing/export or on every existing unexpired reader path.

File queues retain their existing streaming SHA-256 verification, expected size/hash checks, receipt and access identities, manifest contracts and duplicate associations. They use their existing `max_validation_seconds` setting. The queue does not replace a partial file or consume an attempt merely because its login expired.

## Completed and unfinished work

| Saved work | With an expired profile |
| --- | --- |
| Complete collection | Verify and return complete with zero requests |
| Terminal incomplete or failed collection | Verify its committed prefix and retain its original terminal status; `retry_failed` requires fresh access |
| Fresh or resumable collection | Reject expiry before network use; an explicitly configured matching session repair can independently verify and renew access |
| Batch with complete and pending partitions | Reuse complete partitions; defer network work as `access:profile_expired` unless declared session repair applies |
| Complete file queue | Verify all files and return complete with zero requests |
| Mixed, fresh or partial file queue | Preserve saved files/partials and report deferred file count; run again after preparing a valid profile |

File queue reports include `deferred: {"reason": "access:profile_expired", "files": N}` when work needs renewed access, otherwise `null`. Collection replay metrics identify the engine as `verified_checkpoint` and label profile evidence `saved_profile_metadata_only`, with `http_access_verified: false`. These labels distinguish local integrity from a fresh remote verification.

Scoped operation restrictions and cooldowns survive profile revisions and retries. A valid declared collection renewal continues to use the existing matching probes; expiry does not silently broaden access. Since a48, completed individual downloads and pinned Hub datasets also support [verified local replay](NATIVE-REPLAY.md), preserving their original sealed grants and native content proofs. Direct attachment inventory and relationship traversal entry points retain their existing access behavior; their completed individual files can replay through the downloader.

The implementation separates local data availability from network access, informed by the [Hugging Face Hub downloader's explicit local-only cache path](https://github.com/huggingface/huggingface_hub/blob/main/src/huggingface_hub/file_download.py). V3 adds its own checkpoint and artifact validation; it does not depend on Hugging Face's cache or add a package.
