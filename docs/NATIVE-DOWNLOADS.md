# Native HTTP download evidence and recovery

Enable `native_downloads: {}` together with `capture_browser_files: true` in a new `ExploreRequest` or acquisition browser job. The same object is available to `explore_site` and `acquire_discovered_resources` through MCP. Leaving it absent preserves the earlier request identity and omits native response capture. A44 content inspection applies to all new browser captures independently of this option. Enabling it changes the capture contract and requires a new UI output generation.

```sh
.venv/bin/magic-scraper explore https://example.org/catalog \
  --capture-browser-files \
  --native-download-options examples/native-downloads.json \
  --out runs/native-exports
```

Replace the example URL with your target. Automatic file readers remain separate acquisition options, such as `jsonlines: {}` or `delimited: {}`. Native evidence does not change reader selection.

## Evidence and correlation

The Chromium Fetch gate checks scope, addresses, robots, access state, read policy and budgets before native requests without Network IDs and ordinary redirect hops that Playwright does not route. Response interception records status and bounded headers against the actual Fetch ID. Initial ordinary requests retain their normal route owner; a46 also records explicitly sourced response metadata for their exports. See [ordinary form responses](ORDINARY-RESPONSES.md) for schema-3 captures, candidate ambiguity and header handling. Observation spends no additional HTTP request and does not re-fetch bodies.

Three exported JSONL artifacts are sealed in the UI checkpoint and snapshotted by acquisition:

| Artifact | Contents |
|---|---|
| `native-responses.jsonl` | Request/response identity, action/window/frame/profile provenance, status, transport error, allowed headers, redacted URL, full URL hash, redirect parent and metadata limits |
| `native-downloads.jsonl` | Actual Download events, saved/failed/interrupted/uncommitted outcomes, captured payload identity and conservative response candidates |
| `native-retries.jsonl` | Failed attempts, source responses, branch status, backoff and next eligible time |

Headers retained are Content-Type/Length/Disposition/Encoding, ETag, Last-Modified, Retry-After, Location and CF-Mitigated. Location URLs are sanitized. Cookie and arbitrary token headers are excluded. Saved payloads remain in the existing content-addressed browser file store. Failed transfer text can contain private URLs, so evidence stores `canceled` when recognized, otherwise the bounded exception type.

CDP Download events do not expose a Fetch ID. Payload links therefore remain `candidate`, `ambiguous`, `unmatched` or `not_applicable`. One same-URL candidate is still a candidate, not proof of identity. Concurrent same-window/same-URL downloads retain every candidate. Generated blob/data files have no fabricated HTTP response. Event provenance records the active observation context, not a proof of arbitrary asynchronous causality.

A popup can download before its stable window ID is assigned. Evidence refreshes that ID only from the actual owning page after resolution. If a failed branch closes first, the empty target and `responses_without_resolved_target` count remain explicit; a later retry does not invent a join to its new window.

The existing exploration CLI can return exit 2 even with `ui_frontier_status: "exhausted"`, because its top-level report still does not assert whole-site completeness. Inspect the frontier and retry evidence separately.

## Durable retry behavior

429 and 503 are retryable by default. The failed eligible read branch stays in the frontier. Resume replays its verified page/window/action path after the deadline; it does not resume a partial HTTP byte range. Already committed sibling files remain available and repeated identical captures deduplicate through their existing identities.

`Retry-After` seconds and HTTP dates are preserved. A bounded exponential backoff with jitter supplies a minimum delay; missing or invalid headers use that fallback. An unrepresentable date/delay, truncated metadata or duplicate allowed response header creates an explicit hold instead of silently shortening an unknown server deadline. A healthy public page cannot clear that hold.

The default `max_wait_seconds: 0` returns a resumable partial result when work is not yet due. Raise it to wait up to the configured aggregate duration during one invocation. No waiting occurs inside a paused response handler. Known origin cooldowns remain enforced even when `retry_failed` is requested. Explicit `retry_failed` can clear an indeterminate native metadata hold and retry a failed branch; it does not clear a known future deadline. A repeated nonretryable failure gets one attempt per explicitly retried run, within the lifetime ceiling.

401, 403, 404 and explicit challenge evidence remain distinct failures. A 403 is not labeled CAPTCHA. Native credential renewal and provider-specific challenge solving are not introduced by this option. Profile identity remains bound to the UI generation.

| Policy option | Default | Meaning |
|---|---:|---|
| `retry_http` | true | Allow automatic eligible transient retries |
| `retry_statuses` | [429, 503] | Explicit subset of 408, 425, 429, 500, 502, 503, 504 |
| `retry_transport_errors` | true | Retry recognized transient errors when CDP supplies their response-stage evidence |
| `max_attempts` | 3 | Lifetime attempts for a repeatedly failing branch, including its initial attempt; maximum 20 |
| `max_wait_seconds` | 0 | Aggregate wait allowed per invocation, up to 30 seconds |
| `max_responses` | 10,000 | Retained native request/response receipts |
| `max_download_events` | 10,000 | Retained native Download event receipts |
| `max_header_count` | 128 | Response header entries inspected |
| `max_header_bytes` | 16,000 | Allowed header bytes retained |
| `max_pending_events` | 128 | Per-channel Fetch/ordinary-observer limit; native overflow closes the context, ordinary overflow quarantines affected unsealed HTTP captures |

In retry artifacts, `attempts` counts recorded failed HTTP attempts; a later successful replay is represented by its observed transition and saved download, not an extra failure-history entry. The attempt ceiling still includes the initial attempt.

Raising `max_*` execution ceilings preserves the generation and acquisition child identity. Changing retry semantics requires a new generation. Lowering storage bounds below retained evidence is rejected. `native_retry_wait`, `native_retry_attempt_budget`, `native_retry_manual_hold` and explicit failure reasons distinguish pending recovery from completed work. Full-site completeness is never inferred from an exhausted eligible UI frontier.

## Limits

Headers establish response evidence, not complete transfer or content validity. A44 separately inspects saved bodies and quarantines login/challenge pages before extraction, including HTTP 200 responses. [Content validation and file probes](BROWSER-CONTENT.md) describes detection limits, schema compatibility and explicit verified renewal. Browser-internal retries and unsupported download mechanisms need separate measurement. Logical metadata/concurrency limits do not cap browser-native memory or temporary disk use. A burst beyond the handler limit closes the isolated context; interrupted requests do not become completed evidence. Branch replay conservatively honors saved origin cooldowns, including origins visited elsewhere in the workflow.

Primary references: [CDP Fetch protocol](https://github.com/ChromeDevTools/devtools-protocol/blob/master/pdl/domains/Fetch.pdl), [CDP Browser download events](https://github.com/ChromeDevTools/devtools-protocol/blob/master/pdl/domains/Browser.pdl), and [Crawlee browser response handling](https://github.com/apify/crawlee/blob/master/packages/browser-crawler/src/internals/browser-crawler.ts). These sources informed the design; they do not establish successful bypass of real challenge providers.


## Automatic browser-export renewal (a45)

An optional browser-job `session_repair` now performs verified same-profile renewal and targeted replay. See [the contract, limits and example](BROWSER-RENEWAL.md). Older manual preparation/retry instructions remain valid. API `harvest.session_repair` does not configure browser jobs.
