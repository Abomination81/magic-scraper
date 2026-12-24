# Popup and tab exploration — a34

Enable `discover_popups` to inventory controls and capture APIs across windows opened by an explored action. V3 preserves the opener, including `window.opener` dependencies, and replays the full window context before continuing a child path. The setting is optional; older single-page checkpoints retain their identities.

## Explore a published multi-window page

```sh
.venv/bin/magic-scraper explore https://the-internet.herokuapp.com/windows \
  --discover-popups --max-targets 3 --max-target-wait-seconds 2 \
  --max-action-depth 1 --max-states 8 --max-actions 10 --max-requests 80 \
  --max-seconds 120 --no-static --out runs/public-windows
```

Repeat the command to resume. The same options are available in the existing MCP `explore_site` request. Exploration deliberately reports bounded partial coverage, so CLI exit code 2 is normal even when `ui_frontier_status` is `exhausted`. This practice page demonstrates window discovery; it does not expose a record API.

## Automatic acquisition

Set `discover_popups: true` on an `acquire-site` browser job. Start from [acquisition-popup-windows.json](../examples/acquisition-popup-windows.json), then configure the publisher URL and exact allowed hosts. Run:

```sh
.venv/bin/magic-scraper acquire-site --spec examples/acquisition-popup-windows.json --out runs/windows-workflow
```

Observed GET resources enter the existing durable frontier. Supported concrete JSON POST/GraphQL captures become resumable API jobs, preserving the selected query and filters. No endpoint is inferred merely from a button label. Each captured API association includes an immutable `browser_report` receipt; join its `request_ref` and action to the report's network entries, target inventory and replay path. This makes the creating action and opener inspectable after later browser passes change their reports.

An API behind authentication still uses the configured access profile and existing read/renewal contracts. Opening another window does not extend host scope, private-network access or write permissions. Ordinary download links use existing file discovery. Since a35, [browser-created file capture](BROWSER-FILES.md) optionally preserves generated exports and native downloads with action/window provenance.

## Identity, replay and attribution

A branch inventories all scoped open targets, their frames and controls. Controls/actions/DOM items carry `target_id`. Target graph nodes connect states to their windows, actions to created targets, and openers to children. Aggregate state fingerprints include target lifecycle and URL evidence as well as each target's bounded DOM inventory.

A child identity binds its creator, creating action, observed window name and first observed navigation URL hash. Runtime browser IDs and arrival order are not durable identifiers. Actual opener evidence supersedes the active-action creator when available; a `noopener` window can have a creator without an opener. Named-window reuse retains the original identity while current URL/state changes. Identical simultaneous unnamed children are ambiguous and fail explicitly. Window names and URLs are observed values, not proof of application identity.

Replay starts in a fresh browser context, recreates the parent path, checks the complete expected context, then acts on the identified target and frame. It preserves openers needed by child code. A missing/closed target or changed context remains a failed branch. Existing `retry_failed` can retry; stable remote drift may require a new generation.

Network records retain both the action active when the request started and the last action on its owning target. Late responses do not overwrite those fields. The browser may emit a popup's initial navigation before exposing its page; V3 retries the actual frame association after settling. It never matches windows by URL alone or arrival order. Unresolved associations remain `target_pending`, counted in `unresolved_target_requests`; `target_attribution_complete` describes this separate metadata coverage. Historical requests from an interrupted branch can remain unresolved even after a successful retry. Those records are not assigned fabricated lineage, and their presence alone does not mean a captured dataset is incomplete.

A populated `about:blank` document can inherit its creator's document base URL for DOM/API source evidence. Empty blank windows are treated as pending navigation. Closed and excluded targets stay visible in the inventory. Unknown lifecycle failures and targets created during inventory remain explicit failures.

A50 plain popup discovery uses native HTTP admission while retaining actual browser Network events for response and target provenance. This avoids the measured Chromium stall on `window.open('')` plus `document.write`. Generated-document API bodies and catalog entries are captured; observed request headers carry an explicit `request_headers_complete: false` marker because the driver can fail to deliver its complete-header event. Host, read-method and request-budget checks still apply before traffic proceeds.

When `event_capture` or `capture_browser_files` is selected, their existing request/response correlation remains in use. Generated `about:blank`/`about:srcdoc` targets explicitly report `generated_document_network_capture_unavailable`; DOM inventory and generated blob exports can still be useful, but network completeness is not claimed. Ordinary HTTP popup/frame capture remains supported. The [upstream issue](https://github.com/microsoft/playwright/issues/43496) describes the underlying cross-session attribution problem.

## Limits and browser support

- `max_targets` defaults to 8, including the root and closed targets created within one branch. It can increase on resume. One overflow entry is retained for detecting the stop; additional pages are closed. This is a logical discovery bound, not a hard browser-process or memory quota.
- `max_target_wait_seconds` defaults to 2 and can increase on resume. Pending/empty targets are allowed at most the larger of this value and `settle_timeout` in each settling pass. A timeout leaves the branch pending. Arbitrary timers that create a popup after the observation window are not covered.
- Frame and control limits apply across all windows in one state. Existing action, branch, time, request, captured-byte and checkpoint limits still apply.
- Enabling popup discovery changes the capture contract and requires a new output directory. Raising target count/wait bounds can resume the same generation. Keep the selected browser engine unchanged when resuming.
- `auto` tries Obscura first. Popup-enabled runs additionally probe page creation, initial navigation interception, DOM access, opener identity and opener JavaScript continuity. Unsupported engines fall back to Chromium with saved evidence. Explicit `obscura` fails if the required checks fail. These synthetic capability probes make no publisher requests.

The recorded public trial selected Chromium after Obscura's initial navigation/interception probe failed. This is evidence about the installed runtime and that run, not a claim that every Obscura version lacks popups.

`exhausted` describes the eligible observed frontier within the chosen limits. It does not prove all windows, hidden states, record variants or remote data were acquired. Completed reuse validates local checkpoints/artifacts without opening a browser; it does not check freshness.

Primary API references: [Playwright pages](https://playwright.dev/python/docs/pages) and [Playwright's page-event tests](https://github.com/microsoft/playwright-python/blob/main/tests/async/library/test_browsercontext_page_event.py).
