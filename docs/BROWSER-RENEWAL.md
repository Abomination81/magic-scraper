# Verified browser-export renewal

V3 `3.0.0a45` can renew a declared scoped session and resume the matching failed browser export. Configure `session_repair` on `ExploreRequest` or an acquisition `browser_jobs` entry. The existing `harvest.session_repair` applies to API jobs; it does not configure browser jobs.

The profile must already exist. The preparation uses the same profile, host scope, private-address policy and robots policy as exploration. At least one independent `response_kind: "file"` probe is required. See [the example](../examples/browser-renewal.json), [session preparation](SESSIONS.md) and [file probe contracts](BROWSER-CONTENT.md). A saved browser login is useful only while the site accepts it; local storage lifetime and remote session lifetime differ.

## Recovery sequence

1. Retain failed download evidence and quarantine login/challenge payloads. Keep eligible sibling captures available to configured readers.
2. Match the failed request to a declared file probe using its scoped operation binding and a second exact export-selector digest. Query pages and POST selections are not interchangeable, even when their reusable credential scope is shared. Only opaque identifiers enter renewal receipts.
3. Close the browser context, runtime and old profile lease while retaining the durable UI lock. Persist a started attempt and reserve its maximum request/byte cost before preparation.
4. Run the preparation, independently verify all probes and atomically save the same profile identity with a newer revision. Failed preparation retains the prior local profile. Verification does not solve a challenge by itself; the declared preparation must actually restore access.
5. Grant replay only to matching failed branches. Preserve unrelated failures, cooldowns, native attempt ceilings and raw quarantined captures. Replay still requires the saved DOM fingerprints.

Authentication-required, forbidden and challenge outcomes qualify only when every failing candidate has a matching probe. Format mismatches, unknown encodings, missing/uncertain response metadata, unmatched requests, 404s and mixed unrelated failures do not trigger credential renewal. Ambiguous candidate associations remain ambiguous; all candidates must match.

Root/navigation exports, popup and frame paths are supported. Regular browser capture supports declared read-only POST templates, including recognized ArcGIS form reads. The optional native response observer currently owns Fetch requests without a Network ID. Some ordinary form-navigation downloads therefore lack its response metadata; with `native_downloads` enabled those captures remain quarantined as `response_uncertain`. This increment preserves that limit rather than inventing response evidence.

## Limits, checkpoints and reports

- `max_session_repairs`: attempts in this invocation, default 1, range 0–3. Zero retains failures for a later run.
- `max_session_repair_attempts`: attempts over the entire UI generation, default 3, range 0–20. Repeated resumptions do not reset it.
- Exploration and preparation share the invocation's request, captured-byte and elapsed-time budgets. Browser action and branch limits continue across replay passes. Preparation also retains its own smaller limits. Captured bytes are representations, not exact wire traffic.
- `browser_renewal` reports attempts, verified/replayed states, pending targets, grants and stop reasons. Known or indeterminate origin cooldowns remain authoritative. Automatic renewal does not set broad `retry_failed`.
- If a process stops after private profile promotion but before its UI receipt, the profile's matching atomic renewal marker and measured preparation cost restore the grant. If promotion cannot be proven, the attempt remains interrupted and its conservative reservation is explicitly reported as estimated cost.
- Checkpoint validation checks retained capture/response evidence, request-context ownership, attempt limits, costs and grants before browser I/O. A revoked operation cannot reuse an earlier grant merely because stored cookies are unchanged.
- Completed reuse performs no browser preparation or requests. Successful recovery never makes an earlier login payload eligible for extraction.

The option is omitted from serialized requests when absent, preserving older UI identities. Adding or changing the preparation/probe contract requires a new output generation. Runtime ceilings may increase while resuming the same contract; lowering the lifetime ceiling below retained attempts is rejected. The manual prepare-and-retry path remains available.

## Usage

The existing `explore_site` MCP tool accepts the complete [example request](../examples/browser-renewal.json). For acquisition, put it under `browser_jobs` and keep the top-level discovery profile and scope aligned.

The CLI accepts the preparation object in a separate JSON file:

```sh
magic-scraper explore https://data.example.org/exports \
  --profile business-exports --capture-browser-files \
  --session-repair preparation.json \
  --max-session-repairs 1 --max-session-repair-attempts 3 \
  --out runs/captured-exports
```

`preparation.json` contains the example's `session_repair` object. Supply the actual site readiness selector and a positive prefix or full SHA-256 for its export. Optional account/object probes can tighten verification. A prefix alone does not prove the account, full schema or dataset completeness. File probes require a complete bounded HTTP 200 response; browser-only device credentials and unbounded exports may need another acquisition strategy.

The implementation uses existing browser/session/probe components and adds no dependency or MCP tool. Structural challenge detection, bounded exploration and retained evidence do not establish universal CAPTCHA handling or complete website coverage.
