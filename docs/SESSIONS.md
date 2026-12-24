# Access profiles, operation credentials and verified repair — a26

A named profile carries supported browser storage into browser exploration, HTTP discovery, API collection and direct downloads. New preparation defaults to `credential_policy: "scoped"`. Selected authorization headers belong to a concrete request context instead of being shared across one origin.

## Prepare and verify a session

```sh
.venv/bin/magic-scraper prepare-session \
  'https://api.worldbank.org/v2/country?format=json&per_page=100' \
  --profile worldbank --ready-selector body --ignore-robots \
  --probes examples/session-probes-worldbank.json
.venv/bin/magic-scraper harvest \
  --recipe examples/session-worldbank.recipe.json --profile worldbank \
  --ignore-robots --session-repair examples/session-repair-worldbank.json \
  --out runs/worldbank-session
```

This public example demonstrates independent HTTP verification and resumable collection; it requires no login. For a protected site, choose its actual ready selector and read probes. `--headed` opens a browser for the user to complete login/challenges. Scripted password/file fills remain rejected. Existing Chrome profiles, password managers and V2 credentials are not imported.

MCP exposes the same contracts through `prepare_access_profile(PrepareSessionRequest)`, `inspect_access_profile` and `harvest_api(HarvestRequest)`. `--probes` takes a bounded JSON array; `--session-repair` takes a JSON preparation request. POST probes require an original private `request_ref`, `requests_dir`, and existing read-contract validation. GraphQL mutations and unknown-effect requests are not valid probes.

Each probe declares its URL/method, record-array `row_path`, optional `item_path`, `min_records`, row `required_fields` and response-root `expected_values`. Use expected values for a known tenant/selection where the API exposes them. JSON error envelopes, missing arrays/fields, unexpected values and truncated responses fail verification. Probes do not follow redirects. Empty collections require explicit `min_records: 0`. `response_kind: "object"` verifies a selected JSON object with required fields, expected values or `expected_types`; see [native access](NATIVE-ACCESS.md) for pointer semantics and a runnable ArcGIS example.

Preparation restores the existing profile into a candidate context, performs configured actions, observes the ready selector and checks the final document. It captures storage and closes the browser before independent HTTP tests. Only after successful checks and cleanup does an atomic write promote the candidate. Failed/cancelled preparation retains the saved profile. Remote actions cannot be rolled back: the server may invalidate an older session even when local promotion fails.

Without probes, readiness remains `selector_observed`, `http_access_verified` is false, and scoped preparation preserves access failures. Successful probes set `http_probes_verified`; metadata contains opaque references and response hashes/counts. This verifies declared reads at that time, not every API or future access. `http_access_verified` becomes false when stored credential/storage material changes; `verified_probe_count` retains the historical count.

## Request credential selection

A44 adds `response_kind: "file"` probes with an exact byte prefix or complete expected SHA-256, optional media types/minimum bytes and mandatory complete-response/content checks. These verify the particular export before promoting renewal; they do not clear unrelated operations or native retry holds. See [file probe contracts and browser recovery](BROWSER-CONTENT.md) and [the probe array example](../examples/session-probes-file.json). Automatic browser-branch renewal is not yet wired; prepare the same profile explicitly, then retry its failed UI work.

Private bindings include stable profile identity, method, normalized URL, body hash, selected headers, revision and an integrity hash. Public recipes/captures carry only an opaque `access_binding`.

- Different paths, query filters and POST/GraphQL bodies retain separate headers.
- Recognized page/offset positions and unambiguous GraphQL cursor variables normalize using the collector's paging rules. Filters, sorts, page sizes and body-bound credentials retain their identity.
- Unknown cursors and ambiguous paging retain exact identity. A pinned recipe that changes context stops rather than selecting another operation's credentials.
- Unrelated endpoints receive no selected headers in scoped mode. Cookies still follow domain/path/secure/expiry rules; user-agent reuse remains profile-wide.
- A bound redirect cannot forward its header into a different context. Unbound requests may follow permitted redirects and select the destination's own binding.
- Regular browser discovery records headers only for successful JSON record responses. Conflicting headers for an existing binding require preparation/verification. Preparation permits renewal but rejects conflicting observations within one candidate run.

Selected headers are `Authorization`, `X-API-Key`, `X-App-Token`, `X-CSRF-Token` and `X-XSRF-Token`. Custom headers, ambiguous multi-account state, unusual cursors and per-request rotating signatures need explicit adapters. Local profile identity is not proof of the remote account; expected probe values and resume anchors provide narrower checks.

## Automatic repair and resume

`HarvestOptions.session_repair` configures preparation; `max_session_repairs` defaults to one and accepts 0–3 per invocation. It requires scoped credentials, matching profile/host grants/network policy, and a probe matching the selected operation. Generic GET, JSON POST, supported GraphQL, core ArcGIS layer collection and Socrata row collection can use it. ArcGIS/Socrata accept a pinned source binding and derive exact registered reads under their native resource contract. Tableau still rejects a pinned generic binding. See [native access](NATIVE-ACCESS.md) for phase coverage, checkpoint rules and remaining native integrations. Legacy-profile captures do not claim a pinned operation binding.

On an expired local profile or authentication-required, forbidden or challenge response, the wrapper releases the collector's profile lease, prepares/verifies the candidate, then resumes the same page-atomic checkpoint. Record keys, committed rows, totals and resume-anchor checks remain authoritative. Successful verification clears only the selected operation's gate; unrelated failures and Retry-After deadlines remain. Budget exhaustion or failed renewal preserves partial work.

Collection and renewal share remaining request, response-byte, page and time budgets. Browser accounting covers observed response bodies, not wire bytes or RSS; browser buffering/cleanup may exceed a soft boundary. `job.json` contains this invocation's repair receipts and combined metrics. Private `session-repair.json` retains the latest 20 attempts across runs, including started receipts when a checkpoint exists. Completed reuse sends no requests and retains history. A crash before the first checkpoint cannot leave a job-local receipt; profile promotion remains atomic.

`acquire-site` accepts `harvest.session_repair`. Only API jobs matching its declared probes receive automatic repair. Shared gates permit that explicit repair path while enforcing cooldowns. Child `job.json` and `session-repair.json` contain details; generic public-report sanitization redacts the field named `session_repairs` in parent `jobs.jsonl`.

Changing a token embedded inside a pinned POST body creates a new request generation. Repair does not edit immutable bodies or silently change accounts/filters. Capture and compile the new request into a new collection destination.

## Existing profiles and storage

Schema-1 profiles without a policy remain readable as `legacy_origin`. Exact observed bindings take precedence, but unobserved paths retain origin-header fallback. `prepare-session --credential-policy legacy_origin` explicitly retains selector-only clearing of repair gates while preserving cooldowns. Preparing an old profile with the new default migrates it to scoped selection, drops origin fallback, and retains stable identity. Re-observe/verify operations and files that need selected headers.

Profiles retain cookies, local storage, IndexedDB, per-origin session-storage snapshots, user agent, scoped headers and access state. New contexts seed session storage once per origin; distinct tab states for one origin are not preserved independently. HTTP cookie rotation is saved on normal close. A crash may lose the latest rotation while record checkpoints remain durable. Browser-partitioned cookies are excluded from HTTP replay.

Profiles live in the [local data directory](../SECURITY.md#local-data) under `profiles/`, with directory mode 0700, file mode 0600, atomic writes, a single-writer lease, symlink rejection and an 8 MB stored-size cap. **Profiles are private plaintext JSON, not encrypted vault entries.** Inspection omits values. Origin grants include scheme/host/port and cannot change in place. Default lifetime is 12 hours; expiry permits repair but does not revoke the remote session. Completed jobs retain their profile identity requirements.

The bridge transfers supported storage/headers, not browser TLS/device signals, IP affinity or the full runtime. Automatic secret-provider login, distributed leases, encrypted storage and universal CAPTCHA solving remain outside this implementation.

## Source basis

[Playwright authentication](https://playwright.dev/python/docs/auth) describes browser storage reuse. Its [APIRequestContext documentation](https://github.com/microsoft/playwright/blob/main/docs/src/api/class-apirequestcontext.md) distinguishes shared browser/API cookies from isolated HTTP contexts. V3 verifies independent HTTP replay after browser preparation. Operation bindings, candidate promotion and bounded resumable repair are local implementation choices tested against the scraper's collection contracts.

## Hub repository and file handoffs

A26 applies typed revision probes and bounded renewal to Hub listings and exact selected files. Its sealed descriptors preserve repository/commit/path/hash identity while keeping signed CDN delivery anonymous. See [Hub acquisition](HUB.md) for `HubRequest.session_repair`, budgets, artifacts and a runnable public example. Browser readiness uses the remaining global deadline so a normal readiness timeout can settle before context shutdown.

## ArcGIS parameter credentials (a28)

A scoped profile can capture `X-Esri-Authorization` and query/form `token` or `apiKey` values from the browser's recognized ArcGIS layer reads. Form probes use the captured private `request_ref`; its encoding and secret-free body must match the original request. Preparation verifies the replacement through HTTP before promotion. Failed renewal retains the saved material and committed records, while request/byte costs remain charged. See [native access](NATIVE-ACCESS.md) for supported endpoints and a runnable public form example.


## Automatic browser-export renewal (a45)

An optional browser-job `session_repair` now performs verified same-profile renewal and targeted replay. See [the contract, limits and example](BROWSER-RENEWAL.md). Older manual preparation/retry instructions remain valid. API `harvest.session_repair` does not configure browser jobs.
