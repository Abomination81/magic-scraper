# Browser download validation and scoped file probes — a44

A46 adds [ordinary form-response evidence](ORDINARY-RESPONSES.md). Captures using that evidence have schema 3 and inspection version 2; the schema-2/native-only behavior described below remains supported without rewriting old records.

Every new browser capture now validates the saved payload before it can become an extraction source. This applies to HTTP attachments and generated blob/data files, with or without `native_downloads`. A successful byte transfer and an HTTP 200 response can still contain a login or challenge page.

## Capture eligibility

New schema-2 records in `browser-files.json` include an `inspection` bound to the capture identity, original SHA-256 and byte count. It records body classification, bounded reason identifiers, inspected-byte hash/count, scan completeness and a summary of native response candidates. Diagnostics omit HTML text and form values. Original bytes remain in the private content-addressed store, including quarantined responses.

The inspector first distinguishes HTML from ordinary data. HTML streams through EOF with a 64 KiB input chunk, bounded token/depth state and bounded title/heading text. It recognizes coherent challenge-page elements with a matching title/heading, and active password forms with a matching login title. Quoted code, templates, comments, script strings and explicitly hidden examples do not supply those signals. UTF-8 and BOM-marked UTF-16/32 are supported. Parser/encoding limits remain `inspection_limit`; HTML named as a data file becomes `content_mismatch` unless stronger access evidence applies.

Non-HTML inspection reads at most 64 KiB and records whether that covered the file. `no_access_signal` means this inspection found no access-page signal; it is not whole-format validation, remote freshness, or proof of full data access. The selected CSV/JSON/archive/PDF/etc. reader still validates its own input. The HTML inspector does not execute scripts or compute stylesheet visibility; structurally unfamiliar or dynamically assembled access pages can escape these detectors.

Native response evidence remains separate. Header/status failures override a clean body result. Unmatched, unobserved or incomplete native candidates remain uncertain and cannot feed readers. Ambiguous same-URL candidates retain their ambiguity; no unique response join is invented. A generated file has no fabricated HTTP status. Without native response capture, the body can be eligible while the response remains explicitly unobserved.

## Quarantine and resume

A failed payload is retained as evidence, marks its UI branch incomplete, and produces `browser_file_quarantined:<classification>` in acquisition. It cannot become a reader job when a later retry succeeds. Eligible immutable sibling files can be extracted while the parent browser job remains partial. The overall workflow remains incomplete until its outstanding work is resolved.

Body access failures revoke the actual observed request operation, including one previously verified by a file probe. Ambiguous operation candidates are conservatively held; unrelated restrictions remain. Explicit repair and `retry_failed` replay the existing UI path. A root download that fails inspection also retains a durable hold; ordinary resume does not repeatedly send the failed request.

Standalone readers reject a mixed browser manifest containing quarantined data. Acquisition creates separate immutable eligible source manifests, so configured readers can consume good siblings independently. Reuse recomputes inspection against the original file; changing and re-sealing an eligibility label cannot bless the original login/challenge bytes. Native checkpoint validation also checks the saved response summary against its original candidates.

Legacy schema-1 captures remain readable with their existing identities. They do not acquire a fabricated historical inspection. Readers screen their original bytes without rewriting sealed manifests. Old completed valid sources retain their reuse behavior; legacy invalid payloads now fail instead of entering extraction.

## Verify access to the export

`prepare_access_profile` / `prepare-session` accept a `response_kind: "file"` probe:

```json
{
  "url": "https://example.org/export.csv",
  "response_kind": "file",
  "file": {
    "name": "export.csv",
    "expected_prefix_hex": "69642c76616c75650a",
    "content_types": ["text/csv"],
    "min_bytes": 10
  }
}
```

This prefix is the exact bytes `id,value\n`; replace both the URL and contract with observed target behavior. [The probe array example](../examples/session-probes-file.json) can be passed to `prepare-session --probes` after configuring the actual signed-in ready page and profile. At least a positive byte prefix (up to 512 bytes) or complete expected SHA-256 is required. Supplying both requires both to match. Media type and minimum length are optional additional checks. A prefix proves only that prefix, not the full dataset schema or account identity.

File probes require one complete bounded HTTP 200 response, reject truncation and redirects, recompute its hash from the retained raw bytes, and apply the same content inspection. Raw probe bytes are excluded from exported observations and receipts. The probe shares the existing preparation request/byte/time budgets; it is intended for bounded export checks, not an unbounded multi-gigabyte verification download. Read-only POST probes retain the existing private request-template requirements. Browser-only exports whose access cannot be reproduced by the HTTP transport need a different verification adapter.

Only successful independent verification promotes the candidate profile and clears the matching operation gate. Failed renewal retains the previous local profile bytes. Unrelated access restrictions, known Retry-After deadlines and indeterminate native metadata holds survive. The existing explicit native retry path can resolve a metadata hold; preparation alone does not erase it.

For browser exports, renewal is currently explicit: prepare and verify the same profile, then resume the acquisition with `retry_failed: true`. This increment does not add an automatic browser-branch renewal wrapper. Existing automatic API/Hub/native-adapter repair remains available under its own contracts. Profile promotion cannot undo remote session changes made during preparation.

The validation deadline is cooperative; it does not impose hard browser RSS, temporary-disk or wire-byte quotas. Source bytes remain necessary for integrity replay. See [browser files](BROWSER-FILES.md), [native response/retry evidence](NATIVE-DOWNLOADS.md) and [sessions](SESSIONS.md).

Primary design references: [Cloudflare response detection](https://developers.cloudflare.com/cloudflare-challenges/challenge-types/challenge-pages/detect-response/), [Crawlee session management](https://crawlee.dev/python/docs/guides/session-management), [Crawlee blocked selectors](https://github.com/apify/crawlee-python/blob/master/src/crawlee/_utils/blocked.py), and [Zyte error handling](https://docs.zyte.com/zyte-api/usage/errors.html). These inform separate transport/content/access outcomes; no package or paid provider is required by this implementation.


## Automatic browser-export renewal (a45)

An optional browser-job `session_repair` now performs verified same-profile renewal and targeted replay. See [the contract, limits and example](BROWSER-RENEWAL.md). Older manual preparation/retry instructions remain valid. API `harvest.session_repair` does not configure browser jobs.
