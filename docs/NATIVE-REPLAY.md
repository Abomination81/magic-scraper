# Verified file and Hub replay after session expiry

V3 a48 verifies completed individual downloads and pinned Hub datasets after their original access profile expires. Repeat the original command with the original output, URL, selection and named profile. Local replay creates no HTTP client or browser and leaves profile bytes unchanged. It reports `local_replay: true` and `verification_scope: "saved_artifacts_only"`; this establishes saved integrity, not remote freshness.

```sh
magic-scraper download https://example.com/export.csv \
  --profile my-session --profiles-dir .magic-scraper/profiles \
  --out runs/saved/export.csv --max-validation-seconds 600

magic-scraper harvest-hub --spec hub-request.json --out runs/saved/hub
```

The existing MCP `download_resource` request now accepts `max_validation_seconds` (default 600; range 0.01–86,400). File queues pass their existing validation limit to child downloads. Hub specifications retain their existing validation setting. An inadequate limit fails validation; increasing it does not change the saved resource identity. The deadline is cooperative and per validation stage, not a hard operating-system timeout or a single whole-Hub deadline.

## What is verified

- Individual files: original request/profile/receipt identity, size, streaming SHA-256, configured expected checksum, and file identity before/after hashing. Sealed native reads retain their original HMAC, binding, source and expected size/hash. Git-backed Hub files also recompute the original Git blob hash; rewriting a local SHA receipt cannot replace that proof.
- Hub datasets: immutable commit, original selection, sealed initial and verification inventories, native issuer/binding, manifest receipt, selected-file membership, file receipts and original Git/LFS content hashes. Existing changed manifests fail. A missing manifest can be reconstructed only if its bytes match the saved original receipt. A different signing key cannot silently replace original grants.
- Existing single-writer locks, symlink rejection and corruption checks remain. File hashing uses bounded buffers. Successful direct replay may refresh receipt timestamps; payload and profile bytes remain unchanged.

Native ArcGIS and related-record attachment files can also replay individually with their original sealed authority. This does not add expired-profile replay to their parent inventory/traversal entry points.

## Unfinished work and renewal

| Saved state | Expired-profile behavior |
| --- | --- |
| Complete individual file | Verify locally; return complete with zero requests |
| Fresh individual file | Reject before creating its output directory |
| Partial individual file | Reject without truncating the saved prefix or rewriting its receipt |
| Complete pinned Hub dataset | Revalidate inventories, grants and payloads locally; return complete only if all checks pass |
| Hub checkpoint with pending file tasks | Preserve verified files and report partial/deferred work; existing bytes alone cannot mark a pending task complete |
| Fresh or unfinished Hub inventory/download phase | Require valid access or the existing explicitly declared, independently verified session renewal |

A completed local Hub check never renews remote access, including when cached access evidence is revoked or local content is corrupt. Corruption must fail local verification. An unfinished Hub run can still renew through its matching declared `session_repair`, preserving good siblings and unrelated access restrictions. Renewed sessions do not turn local-only evidence into a remote freshness claim.

This extends [collection and file-queue replay](LOCAL-REPLAY.md). It was informed by the [Hugging Face snapshot downloader's local cache and selected-file completeness paths](https://github.com/huggingface/huggingface_hub/blob/main/src/huggingface_hub/_snapshot_download.py). V3 retains its own sealed inventories and content proofs; no Hugging Face package was added.
