# Resumable browser state exploration

`explore` extends the static site map with observed browser states, reachable controls, and action-linked requests. It is a bounded discovery stage. The separate `harvest` command owns durable record collection after a supported API has been identified.

## Run

```sh
.venv/bin/magic-scraper explore https://your-site.example/catalog \
  --max-states 30 --max-actions 100 --max-action-depth 6 \
  --max-requests 200 --max-seconds 120 --out runs/catalog-ui
```

Start with an empty destination, then repeat the command with the same destination to resume its `ui.sqlite3` checkpoint. Older exploration directories without this checkpoint cannot be resumed; use a new directory for those observations. MCP exposes the equivalent `explore_site(request: ExploreRequest, output_dir: str)` tool. Reports and local state stay in v3; the original v2 is untouched.

## What the explorer does

1. Inventory controls, links, frames, native options, scroll containers, and visible DOM record/list/table observations, including elements inside open shadow roots. Hidden controls are inventoried but require an observed path to become actionable.
2. Generate eligible navigation actions: menu/ARIA expansion, details summaries, unselected tabs, native option selection, check/radio toggles, scoped links, recognized read/navigation buttons, supplied text values, valid read forms, hover menus, and horizontal/vertical scrolling.
3. Prefer previously untried control/value choices, then explore further combinations within depth, state, branch, and execution limits. Re-inventory after actions so dependent options and virtualized rows can become visible.
4. Replay each branch from the original URL and configured bootstrap in a fresh browser context. Compare the expected parent-state fingerprint before every step. A changed page produces `replay_state_changed` rather than quietly applying the remaining actions to a different state.
5. Capture JSON fetch/XHR responses and associate requests with the action active **when the request started**. Late responses retain that attribution. Add structural API evidence to the shared catalog, with graph edges from actions to API operations.
6. Commit the state, replay path, generated actions, pending frontier, transitions, request evidence, API catalog and graph together after each completed browser branch. A killed invocation replays only work after the last committed branch. Exports are derived from the checkpoint. When enabled and UI traversal finishes within budget, drain the existing static discovery queue once for linked pages/assets and supplied seed URLs; this static pass retains its existing limits.

The state fingerprint includes bounded visible text, control state, options, links, frame paths, and DOM item observations. It normalizes common timestamp text. It is a practical change detector, not a proof of application-state equivalence; dynamic content may prevent reliable replay.

## Inputs and policy

| Input | Effect |
|---|---|
| `--form-values values.json` | Object mapping CSS selectors to candidate string lists; the selector must match an inventoried input. Values are not guessed from arbitrary business context. |
| `--actions actions.json` | Explicit click/fill/select/press/wait_for/scroll bootstrap before the root and each replay. Execution counts toward the action budget. |
| `--click-selector SELECTOR` | Enables a matching inventoried control with an otherwise unknown action label. Does not override dangerous-action, disabled-control, credential-field, or network policy. |
| `--allow-read-post URL` | Enables an exact configured read-only POST endpoint during exploration. Compilation separately requires `--read-post` for ordinary JSON POST. |
| `--allow-host HOST` | Adds an exact target/API/CDN host, including a port when present. |
| `--no-follow-links` | Keeps automatic UI link navigation disabled. Static discovery is a separate setting. |
| `--no-static` | Omits the final HTTP/static queue drain; browser snapshots still contribute static evidence. |
| `--har capture.har` | Imports bounded HAR evidence into the same discovery catalog before exploration. It does not establish a logged-in session. |

Supported bootstrap actions are the same typed actions used by browser capture. They execute on the main page; automatic explored paths preserve frame context separately. Use `prepare-session --headed` for credential entry and `--profile` to restore the resulting state; credential/file values remain excluded from action JSON. Do not use this input mechanism as a credential store.

Unknown button actions and unspecified text inputs are reported as deferred. Known purchase/delete/logout/upload and other non-acquisition labels are excluded. Requests are scoped and private addresses are rejected by default. Robots checks remain active unless explicitly disabled. Non-GET/HEAD/OPTIONS requests are blocked unless a JSON POST endpoint is configured or its selected GraphQL operation parses as a query. GraphQL mutations and subscriptions remain excluded even for a configured POST endpoint. Parsing proves the selected operation type, not a custom server resolver's actual effects. Service workers and browser downloads are disabled in exploration contexts. Discovered download links remain evidence for `download`.

This policy reduces accidental state changes; URL/button heuristics cannot prove that an arbitrary remote GET has no side effects. Scope and DNS checks are not transport-pinned, so this remains a local acquisition tool rather than a hardened public URL-fetching service.

## Browser selection

`auto` starts the installed Obscura locally and checks the interception/navigation, rendered layout, hidden-element visibility, scroll geometry, and frame capabilities required by this explorer. A failed check closes that process and falls back to Chromium. The run saves the measured checks or the failure stage/detail. `obscura` requires a successful check; `chromium` directly selects Chromium.

The selected engine and capability results are saved in every report. Resuming requires the same selected engine; a change stops the run instead of comparing DOM states from different renderers. The a19 public scrolling-page trial used automatic selection and retained its probe outcome.

Install the project's `browser-capture` extra and Playwright Chromium for exploration. Browser processes are owned by the current invocation and closed on normal exit; the user's existing Chrome profile is not attached.

## Budgets and artifacts

Defaults: 30 states, 200 executed actions including replay/bootstrap, 1,000 eligible generated action opportunities, depth 6, 300 controls across frames per state, 30 options per select, 10 frames, 8 scroll steps per control/path, 300 DOM items per frame, 30,000 visible text characters per frame, and 120 seconds. The DOM node inventory is bounded to 10,000 nodes per frame. Inherited request/response/total-byte limits also apply. CLI options expose these exploration limits; typed requests expose all discovery bounds.

Settling uses a 200 ms DOM/network quiet window within a 2-second timeout by default. Slow/polling pages retain a settle-window warning. Some capture tasks get a further bounded wait. Request-event overflow, response-size limits, missing options, truncated text, controls, frames, and remaining branches are reported. Partial native multi-select inventories are not altered because omitted selected options could otherwise be cleared accidentally.

Browser byte accounting covers captured JSON/document responses and inventory data, not all HTTP/browser traffic. Unknown-size JSON bodies are buffered by the browser before size checking. The HTML snapshot and browser DOM can consume additional memory. These limits do not provide a hard total-RSS or wire-byte cap.

| Artifact | Contents |
|---|---|
| `report.json`, `site-graph.json`, `site-map.html` | Shared discovery evidence plus UI states, controls, actions, and relationships. |
| `api-catalog.json` | Discovered/observed API operations eligible for subsequent validation and compilation. |
| `ui-report.json` | Full bounded states, transitions, request attribution, engine capability outcomes, deferred work, and limits. |
| `ui-controls.json` | Control inventory with state provenance, visibility, options, and frame paths. |
| `ui.sqlite3`, `ui.lock` | Sealed incremental checkpoint and exclusive output lock. |
| `states/*.json` | Derived state snapshots regenerated from the checkpoint. |
| `dom-items.jsonl` | Observed row/list text and cells with state provenance and optional DOM record keys. These are observations, not a normalized or complete record dataset. |

Common credential fields/URLs are redacted by the shared report layer. Page content and selected business values are still data; arbitrary sensitive content cannot be automatically recognized.

## Resume, scope and checkpoint evidence

Repeat the same `explore` command or MCP `explore_site` request with the same output directory. `--max-branches-per-run 20` stops after twenty attempted new branches; replay/bootstrap steps also consume `--max-actions`. A budget stop or deadline returns the current branch to the pending frontier. The next run rechecks the parent fingerprint before each step. Requests may repeat when replaying or after a crash; committed successful branches are not deliberately executed again.

State, branch, action, request, elapsed-time, captured-byte, network-event and checkpoint-storage limits can increase on resume. Capture/scope settings—including depth, control/option/text limits, selected URL, bootstrap, form values, enabled POSTs and supplied HAR contents—bind the generation. Changing those requires a new output directory. Profile identity also binds the generation; repairing the same profile can resume, while changing identity is rejected.

`--retry-failed` schedules failed browser paths again and preserves Retry-After deadlines. A changed DOM is not silently accepted as the old state: repeated drift remains failed and may require a new generation. An observed DOM transition with an unsuccessful API capture is still an observation, not proof that data was acquired; use the captured access evidence and supported collection/session tools to repair acquisition. Successful DOM paths are not automatically replayed merely to refresh their API responses.

`ui_frontier_status: exhausted` means the observed eligible paths within the selected policy/depth have been attempted successfully and no known eligible branch was omitted by the branch limit. It does not certify that truncated inventories, excluded inputs, other tabs, all hidden application states or all records were covered. Whole-site and whole-state-space completeness remain false. Depth-bound states retain their control inventories but do not consume capacity for deeper actions outside the selected scope.

Completed local reuse validates the checkpoint and regenerates derived artifacts without launching a browser or making requests. This reuses an observation; it does not assert current remote freshness. State snapshots, the API catalog, site graph and DOM-item exports have deterministic ordering and remain byte-identical on unchanged reuse. Reports retain current-run metrics, cumulative committed metrics and checkpoint generation, so they can change on reuse.

Each checkpoint entry has a full SHA-256 body hash and byte count. A manifest seals its complete entry inventory; independent checks validate state fingerprints, graph references, replay actions, transition targets and frontier provenance. SQLite commits changed entries and the manifest together. Generated state files left by an interrupted uncommitted branch are repaired from the checkpoint. A legacy report alone is insufficient to reconstruct lost pending actions.

Checkpoint payloads default to 128 MiB in total and 20,000,000 bytes per entry; the network history defaults to 100,000 events. Raise `--max-checkpoint-bytes`, `--max-checkpoint-record-bytes` or `--max-network-events` when needed. Storage exhaustion retains the previous committed frontier. These bounds cover encoded checkpoint entries, not SQLite/WAL overhead, export copies, Python objects or browser memory. The explorer still holds its bounded working set in memory; it is not a distributed or memory-flat crawler. Validation checks elapsed time while loading entries; individual JSON/native operations are not preempted by that check.

The private checkpoint retains exact replay values and raw API URLs needed to resume. It uses mode 0600 and remains plaintext, consistent with access profiles and request templates. Public JSON/HTML exports use existing credential redaction. Arbitrary page/business content remains data and is not automatically classified as secret.

## Collection bridge and completeness

Select a concrete read-only GET or supported captured POST record operation from the API catalog, then use `compile-api` and `harvest`. [COLLECTION.md](COLLECTION.md) explains durable collection, pagination inference, and count/snapshot validation. Boolean `has_next` / `hasNext` flags now join the supported terminal-page hints; no terminal URL is guessed from a button label. A6 adds captured GraphQL query compilation and explicitly declared JSON POST collection. Successful record-bearing POST observations save a private body template; the catalog retains the latest reference per operation and action network records retain their observed references. [POST-GRAPHQL.md](POST-GRAPHQL.md) documents private storage and the replay contract. MCP fixtures verify exact 2,507-record exports for GET, JSON POST, and GraphQL workflows; arbitrary UI/API record parity remains unimplemented.

Every successful exploration reports `partial` and `whole_state_space_complete: false`, even when its eligible frontier is exhausted. No observations yields `unavailable`. CLI exit code 2 is therefore expected for a useful bounded exploration. Invalid input, a changed contract, corrupt checkpoint, locked output, or a nonempty directory without a UI checkpoint returns 3.

Named profile continuity and bounded repair are described in [SESSIONS.md](SESSIONS.md). The durable shared frontier and opt-in [popup/tab workflows](UI-TARGETS.md) are now implemented. Remaining work includes closed shadow roots, canvas/map semantics, arbitrary JavaScript-bound controls, robust action learning, UI/API record parity, and stronger platform-specific collection contracts. An observed action-to-request relationship does not prove independent replay or complete source data coverage.


## Concrete API capture handoffs (a23)

Successful supported JSON POST record observations now produce sealed `api-captures.jsonl` entries and private request templates. Captures preserve exact filter values, response shape, profile identity and source action across durable browser resumes. A catalog operation with several captured templates requires an exact capture selection for compilation. [Capture usage](CAPTURES.md) documents standalone compilation, immutable imports and configured browser children inside `acquire-site`.


## Popup and tab targets (a34)

Use `--discover-popups` with `--max-targets` and `--max-target-wait-seconds` to inventory multiple windows in one replayable context. Controls, frames and requests retain target identity; opener-dependent flows preserve their real parent. API captures from those windows enter the existing automatic acquisition pipeline. See [UI-TARGETS.md](UI-TARGETS.md) for identity, replay, generated documents, attribution, limits and runnable examples.
