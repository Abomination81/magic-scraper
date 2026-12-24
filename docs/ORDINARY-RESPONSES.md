# Form-export response evidence — a46

With `capture_browser_files: true` and `native_downloads: {}`, V3 now observes ordinary browser responses as well as native downloads. An admitted read-only form POST can produce an eligible file or a reliable authentication failure that uses the existing scoped session-renewal policy. No POST is repeated merely to obtain its headers.

## Ownership and evidence

The normal Playwright route admits initial requests. The browser Fetch gate admits native downloads and ordinary redirect hops, which Playwright otherwise continues without invoking that route. Each redirected hop receives the same scope, address, robots, read-operation, access and request-budget checks. HTTP 303 method changes are observed; an unapproved POST redirect is blocked before transmission. Redirect receipts retain the actual Fetch ID, Network ID and preceding Fetch ID; an unobserved predecessor is not invented as an observed receipt.

Ordinary response rows explicitly use `source: playwright_response`. Their request/frame tokens identify actual runtime objects within the branch; they are not CDP IDs. URL and POST-body hashes, method, profile, action and target bind the receipt to its request record. The observer reads existing `headers_array` metadata. It does not call `response.body`, re-fetch an export or install another request interceptor.

Attachment and recognized download responses are observed directly. A real Download event can also select an already-observed response with an unfamiliar MIME type or no attachment header. Both event orders are handled. File sealing waits for those metadata tasks to finish. The successful navigation-to-download `net::ERR_ABORTED` handoff is not treated as a transport failure by this observer.

`native-responses.jsonl`, `native-downloads.jsonl` and `native-retries.jsonl` retain their compatible filenames. They now include explicitly sourced ordinary observations. Unrelated image/fetch failures and ordinary asset redirects do not become failed export branches. Browser frame ownership uses actual CDP frame trees, cached before navigation and refreshed between actions; attachment and detachment waits are bounded.

## Conservative associations and recovery

Download events do not identify an exact form request or frame. V3 keeps every plausible candidate from the actual page, action and URL. Two frames posting different selections to one URL retain separate request/frame/body identities, and their ambiguous files remain quarantined. Matching URL text alone does not establish a unique association.

Ordinary or mixed-source captures use schema 3 with inspection version 2 and response mode `browser` or `mixed`. Existing schema-1/2 records, native-only summaries and capture identities remain unchanged. Old quarantine is not silently upgraded. Schema 3 requires one observed, complete candidate before its body can become eligible. Readers still validate the actual file format.

Header limits, repeated fields and ambiguously combined singleton fields prevent acceptance or automatic cooldown shortening. A legitimate HTTP-date comma and a comma inside a quoted filename are handled separately. Missing metadata, unknown ownership and metadata inventory/concurrency exhaustion remain explicit. If observation overflows, affected unsealed HTTP downloads remain uncertain; generated sibling files retain their separate eligibility.

`max_pending_events` applies separately to Fetch handlers and ordinary metadata observers; the combined pending count may reach twice that ceiling. Both sources share the retained `max_responses` inventory. These logical limits do not bound the browser's internal transfer buffers or temporary disk usage.

Reliable 401/403/challenge responses and HTTP-200 login bodies use the existing operation-bound renewal controller when the job declares `session_repair`. Transient eligible responses preserve Retry-After deadlines and durable retry counts. A verified replay can send another POST; metadata observation cannot. Original failed captures and successful siblings remain immutable.

## Usage

Use [the form-export example](../examples/form-export.json) for a new UI output directory. Read-only form admission is determined by the existing protocol adapters and declared request policy. Listing an arbitrary POST URL does not classify a mutation as a read. For authentication renewal, configure [a matching private file probe](BROWSER-RENEWAL.md) using the exact export selection.

No new dependency, paid provider, MCP tool or global configuration is required. Browser-only or device-bound authentication, unknown interactive controls, arbitrary delayed downloads, every cross-process frame arrangement and universal challenge solving are not established by this increment. An exhausted eligible frontier is bounded coverage, not proof of an entire website.

## Reviewed primary sources

- [Playwright Response API](https://playwright.dev/python/docs/api/class-response): actual response ownership and header arrays; stacks may combine repeated values.
- [Playwright Chromium network manager](https://github.com/microsoft/playwright/blob/main/packages/playwright-core/src/server/chromium/crNetworkManager.ts): request ownership, automatic redirect continuation, response ordering and avoiding unsafe POST body re-fetches.
- [CDP Network protocol](https://github.com/ChromeDevTools/devtools-protocol/blob/master/pdl/domains/Network.pdl): redirect-hop identity, optional extra-info channels, duplicate headers and status differences. This increment does not claim raw extra-info was collected for ordinary responses.

Saved source hashes identify the reviewed snapshots of moving upstream branches. The release report records actual-browser, MCP, compatibility and regression results.
