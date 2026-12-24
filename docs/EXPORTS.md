# Resumable asynchronous exports

`harvest-export` / `harvest_export_job(request, output_dir)` follow a background read-export job, preserve its status evidence, seal its result manifest and acquire the result files through the existing resumable downloader. Repeating a completed job validates local files without polling the service again.

```sh
.venv/bin/magic-scraper harvest-export --spec examples/export-huggingface.json --out runs/demo-conversion
```

Exit code 0 means the declared export result was accepted; 2 means pending, partial or attention required; 3 means invalid input or a local checkpoint error. `download_files: false` accepts a complete result manifest without acquiring its files. Check `manifest_ready`, `source_complete` and `files_acquired` separately.

## Polling an existing JSON job

Edit [the JSON job example](../examples/export-json-job.json) to match a known status endpoint. The default contract reads `/id`, `/status`, `/status_url` and `/files`. Files may be URLs or objects containing `url`, optional `name`, `size` and `sha256`. JSON pointers and ready/pending/failed status strings are configurable. An empty successful result requires `empty_is_valid: true`.

HTTP 202 with a scoped `Location` can establish the status URL; a configured `poll_url_template` may contain one URL-encoded `{job_id}`. Once established, the job ID and status location cannot silently change. HTTP 303 supplies the result-file location under this explicit export contract. An unrecognized status stops for inspection instead of assuming completion.

Polling persists `Retry-After` and exponential delay with jitter. Each invocation normally performs one status poll, reports `next_poll_at`, and returns without sleeping through the wait. Repeat after that deadline. Raise `max_polls_per_run` for immediate polls; a future deadline still ends the invocation. Request, byte, runtime, poll-count, metadata, file-count and file-size limits remain independent. At the consecutive polling-failure limit, repair the cause and use `retry_failed: true`; exhausted lifetime `max_polls` requires raising that limit.

## Submitting a read export

Submission is optional. It requires a private saved JSON POST template, its content-hash `request_ref`, and `purpose: "read_export"`. Templates use the existing `magic_scraper.request_templates.save_request(url, "POST", body, directory)` format. Supply `requests_dir`; the job copies and verifies the template into its own private checkpoint. A captured request must actually create a read export. GraphQL mutation/subscription operations are rejected; the purpose declaration alone does not establish an arbitrary POST's effects.

```json
{
  "recipe": {
    "url": "https://publisher.example/exports",
    "submission": {
      "purpose": "read_export",
      "request_ref": "REPLACE_WITH_PRIVATE_TEMPLATE_SHA256"
    },
    "poll_url_template": "/exports/{job_id}"
  },
  "requests_dir": "/absolute/private/request-directory"
}
```

The example reference is a placeholder, not runnable input. Use scoped access profiles for authentication. Credentials do not belong in recipes or public reports.

The job commits submission intent before sending one POST attempt. If the response is lost or the process stops, the phase becomes `submission_uncertain`. A non-idempotent POST does **not** automatically repeat, including with `retry_failed`. Supply `attach_status_url` for the existing server job to resume it. If the service explicitly supports `Idempotency-Key` or `X-Idempotency-Key`, declare that header: retries then reuse one persisted key and obey retry deadlines. Merely sending an idempotency header does not guarantee the service honors it. Submission attempts have their own ceiling using `max_poll_failures`.

Do not use a shared `export_options.attach_status_url` for a workflow containing several exports. Repair a particular child with the standalone tool and its exact original recipe/checkpoint, then resume the parent workflow.

## Hugging Face converted Parquet

The native `huggingface_parquet` adapter reads the Dataset Viewer `/parquet?dataset=owner/repository` response. Pending conversion stays pending; failed or partial conversion stays partial even when every available file downloads. It resolves the `refs/convert/parquet` branch commit and rewrites accepted file URLs to that immutable commit. Config/split/file provenance and expected sizes survive.

The Viewer manifest and Hub commit are separate observations. `snapshot.consistency` therefore states `converted_branch_pinned; viewer_manifest_membership_not_atomic`. This does not prove the converted files contain every row of the original dataset. The existing [Hub acquisition tool](HUB.md) remains the path for commit-pinned original repository files.

The example grants the Hub host and explicitly listed anonymous delivery hosts. Additional legitimate CDN hosts require an explicit grant; credentials are not forwarded to anonymous delivery hosts.

## Automatic workflow handoff

```sh
.venv/bin/magic-scraper acquire-site --spec examples/acquisition-huggingface-export.json --out runs/demo-conversion-workflow
```

The resource frontier recognizes accessible HTTP 202 responses with a scoped status location and the public Dataset Viewer Parquet endpoint. `acquire-site` creates export children, then independent file jobs, then PDF/Parquet extraction. Explicit known recipes may also be appended under `exports`; runtime options go under `export_options`. Scope and access state come from `discovery`. Partial results can feed usable files downstream while the export and parent remain partial.

Automatic handoff is recognition of observed evidence, not a general export-button or arbitrary POST discoverer. Generic jobs still need a matching response contract. Shopify, Salesforce and Bright Data informed the design; provider-specific adapters and paid-provider execution are not included in this milestone.

## Durable outputs and limits

| File | Purpose |
|---|---|
| `export.sqlite3` | Private job state, submission intent, hash-linked events and sealed manifest |
| `export-report.json` | Current phase, completion distinctions, counts, deadlines and artifact receipts |
| `events.jsonl` | Redacted poll/submission evidence |
| `export-files.jsonl` | Redacted file inventory with provenance |
| `manifest.private.jsonl` | Original replayable file URLs and constraints |
| `requests/` | Private copied submission template, if used |
| `downloads/` | Existing resumable transfer checkpoints and original payloads |

One writer holds `export.lock`. Resume verifies state, event order/hash chain and manifest inventory before new work. The recipe, access-profile identity and scope bind a checkpoint generation; use a new directory for a different contract. Runtime ceilings may increase. Private SQLite/templates/manifests are plaintext with restricted permissions, not encrypted storage.

Acceptance establishes acquisition of the declared export result, subject to the remote contract. It does not prove transactionally consistent or complete source records. Expired signed result URLs do not trigger automatic resubmission or manifest replacement. Download limits are inherited from [file acquisition](FILES.md); time and byte budgets are cooperative engine limits rather than hard wire-traffic or process-memory caps.
