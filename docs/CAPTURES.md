# Captured requests and browser acquisition

A24 adds opaque `access_binding` references to newly observed profile-backed captures. The private profile binds selected headers to the request context, with recognized pagination positions normalized. Filters and body-bound tokens retain their identities. Compilation and workflow-owned request copies preserve the binding; a different profile/context cannot silently select another token. Existing A23 captures retain their original integrity hashes. See [operation credentials and verified repair](SESSIONS.md).

V3 preserves concrete POST/GraphQL observations separately from the API catalog's general operation shape. Selecting different filters on the same endpoint creates different private request templates and sealed capture records. Repeated page/cursor positions can feed one collection job without merging unrelated filters.

`acquire-site` / `acquire_discovered_resources` can now run durable browser children, collect their captured read requests, import their discovered GET resources, download files and continue the existing extraction/link-feedback workflow.

## Configure browser work

```sh
.venv/bin/magic-scraper acquire-site --spec examples/acquisition-browser.json --out runs/browser-acquisition
```

The public example explores the scrolling quotes demo and hands its observed GET interface to collection. POST/GraphQL sites use the same `browser_jobs` interface; successful supported POST responses additionally produce captures. `browser_jobs` are explicit seeds, not automatic browser launches for every page. Each request uses the existing [UI exploration controls](EXPLORATION.md): eligible buttons, menus, select options, forms, scrolls, frames and open shadow DOM remain bounded by that engine's rules.

The example deliberately uses shallow resource/action bounds. A partial result can still contain a complete API dataset; inspect each child result. Repeat to resume the browser's eligible pending branches.

Scope, access profile and robots/private-network policy come from `discovery`. Contradictory nested grants are rejected. Additional browser seeds must already be in the discovery scope. A browser child shares the workflow's access states and remaining request/byte/time budgets. Completed children do not reopen the browser on reuse. Runtime ceilings can increase; changing a browser's semantic configuration creates a distinct child generation. Previously scheduled children remain part of the workflow.

```json
{
  "discovery": {
    "url": "https://publisher.example/catalog",
    "conventional_documents": false
  },
  "browser_jobs": [{
    "url": "https://publisher.example/catalog",
    "max_branches_per_run": 10,
    "max_action_depth": 3
  }]
}
```

Replace the illustrative publisher URL. `max_branches_per_run` makes browser work resumable across workflow invocations. Each partially completed child runs at most once per invocation. Captures already available can enter collection while more UI branches remain pending. A browser child does not become complete merely because a dataset child finishes.

## Compile one exact capture

Rendered discovery and exploration write `api-captures.jsonl` when eligible POST responses are observed. The report also includes `api_captures`. Each record contains a content-derived ID, opaque private `request_ref`, response shape/hash, source URL, originating action, evidence ID and capture profile identity. Bodies and credentials are not copied into the public capture file.

```sh
.venv/bin/magic-scraper compile-capture runs/exploration/api-captures.jsonl \
  --capture CAPTURE_ID --requests-dir /absolute/private/requests \
  --out runs/selected.recipe.json
.venv/bin/magic-scraper harvest --recipe runs/selected.recipe.json \
  --requests-dir /absolute/private/requests --out runs/selected-data
```

Replace `CAPTURE_ID` with the exact ID from the file. The matching MCP is `compile_captured_api`, taking a typed `CaptureCompileRequest` with `capture`, optional `requests_dir`, and `allow_read_post`. Compilation preserves that exact request; the collector validates pagination and responses at runtime.

The older `compile-api` / `compile_api_recipe` still accepts unambiguous operations. If the catalog groups multiple concrete POST templates, it now requires selection of an exact capture instead of silently choosing the latest filter. Existing single-template recipes and already compiled jobs remain usable.

## Import captures into a workflow

```json
{
  "discovery": {"url": "https://publisher.example/catalog"},
  "capture_imports": [{
    "path": "/absolute/exploration/api-captures.jsonl",
    "requests_dir": "/absolute/private/requests"
  }]
}
```

The first use snapshots the capture file, verifies each capture and private template, and copies templates into workflow-owned `requests/`. The original capture directory can subsequently disappear without breaking completed reuse. Modifying the original file does not replace a pinned input: append a new input path for new evidence. Captures must match the workflow's profile identity and endpoint scope; an anonymous capture is not silently rebound to an authenticated identity.

Parsed GraphQL query operations and supported read semantics can compile automatically. Ordinary JSON POST imports need exact `read_post_refs` grants on that import. For browser children, the existing `allowed_read_posts` endpoint declarations authorize the browser's supported read POSTs; the handoff converts those declarations into exact captured-reference grants. A successful JSON response alone does not establish that an unknown POST is read-only. Mutations, subscriptions, ambiguous GraphQL operations, opaque persisted queries and unsupported body formats remain uncompiled, with an issue recorded for inspection.

Canonical collection identity resets only page/cursor positions positively recognized by the compiler. Filter, sort, selection, operation and other body values remain part of the private template hash. Page size is preserved. Every distinct capture keeps its source/action association; a growing browser capture file cannot duplicate associations merely because its row order changes.

## Integrity, bounds and completion

- Capture IDs seal their metadata; templates are content-addressed and restricted to private file permissions. Workflow snapshots and pinned templates are verified before new work.
- Browser checkpoints retain captures together with the existing UI frontier and evidence. A missing capture proof/operation or altered checkpoint is rejected.
- Up to `20 × max_operations` distinct capture observations are retained per discovery/explorer generation. Template bodies are limited to 200 KB. Existing response, network-event, checkpoint and workflow metadata/job limits still apply. A capture omission or unavailable template is explicit and prevents a browser child from reporting complete acquisition.
- Original private URLs can be recovered from verified templates even when public reports redact their query values. Private replay files remain plaintext, not encrypted storage.
- A crash after child collection can resume the handoff using the child's existing checkpoint. Completed workflow reuse verifies local artifacts; it does not assert remote freshness.

The workflow pins the full browser report (including observed states, controls, DOM items and network evidence) and capture file. Per-state files, the HTML map and derived browser JSONL exports remain child outputs; the parent validates the authoritative snapshots rather than independently rechecking every derived browser file.

`pipeline_exhausted` covers the configured supported work. It does not prove every hidden UI state, filter combination or source record was visited. Capture data begins with newly observed successful JSON POST record responses; old reports with only an aggregate latest `request_ref` do not retroactively gain missing observations. Missing capture evidence may require a new browser generation.

Operation-specific credential verification/refresh remains subsequent work. Existing profiles restore scoped browser state and selected headers; a visible ready page is still not proof that every API credential is valid. URL-encoded form submissions, arbitrary JavaScript requests, binary/non-JSON protocols, Automa imports and additional native acquisition adapters need their own contracts.

See [automatic acquisition](ACQUISITION.md), [collection contracts](COLLECTION.md) and [exports](EXPORTS.md).

## ArcGIS form captures (a28)

URL-encoded POST reads at numeric ArcGIS layer and `/query` endpoints now produce exact captures. Compilation selects the native ArcGIS ID-reconciliation collector. Query/form tokens require a scoped profile and are removed from exported operation URLs and immutable templates. Captures without the required profile are deferred explicitly. `body_encoding: "form"` survives owned-template copies, import, canonicalization and restart. Default JSON templates retain their previous bytes and hashes. Generic forms and ArcGIS write routes are not granted read access by this change.
