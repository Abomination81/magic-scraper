# Scoped native API access — a28

ArcGIS layer and Socrata dataset collectors can reuse a selected browser-observed credential across the exact reads their native adapters generate. This covers ArcGIS metadata, counts, object-ID inventories and feature batches, and Socrata metadata, counts, keyset row pages and ID/version verification. Generic request bindings remain context-specific.

## Select and verify the original read

Prepare an access profile by observing the original request in a browser, then verify it with a matching HTTP probe. Use the returned opaque `access_binding` in a collection recipe, or let the native collector select the exact matching binding already stored in a scoped profile. Each dataset retains its own binding; one dataset cannot substitute another dataset's header on the same host.

Object probes support native metadata responses. For example:

```json
{
  "url": "https://example.org/arcgis/rest/services/Data/FeatureServer/0?f=json",
  "response_kind": "object",
  "required_fields": ["/fields"],
  "expected_values": {"/name": "Expected dataset"},
  "expected_types": {"/fields": "array", "/maxRecordCount": "integer"}
}
```

`row_path` selects the object; `required_fields` are relative to that selected object. `expected_values` and `expected_types` use response-root JSON Pointers. Supported types are string, integer, number, boolean, array, object and null. Booleans do not pass integer/number checks. An object probe must declare a nonempty field/value/type path. Record probes retain their existing defaults and serialized identities. HTTP success alone cannot satisfy either contract.

SODA3 POST probes still require an exact private request template, `requests_dir`, and a supported read contract. Probe the original browser request, including its parameters and selected columns. The native collector then generates its own pagination/count/verification queries from that selection.

## Public CLI example

```sh
.venv/bin/magic-scraper prepare-session \
  'https://sampleserver6.arcgisonline.com/arcgis/rest/services/USA/MapServer/2?f=json&outFields=state_name,pop2000&returnGeometry=false' \
  --profile arcgis-native --ready-selector body --ignore-robots \
  --probes examples/session-probes-arcgis.json
.venv/bin/magic-scraper harvest \
  --recipe examples/session-arcgis.recipe.json --profile arcgis-native \
  --ignore-robots --out runs/arcgis-native
```

This public service requires no credential; it exercises metadata verification, scoped binding selection and native collection. The existing MCP tools `prepare_access_profile`, `compile_api_recipe` and `harvest_api` expose the same models.

## Derived reads, renewal and evidence

Adapters register an exact method, URL and body after their dataset-specific validation. The runtime keeps at most 256 request fingerprints. Requests with altered filters/bodies, foreign endpoints or unregistered continuations fail before sending a header. Selected headers are omitted from robots reads. Native redirects stop with `native_redirect_requires_new_contract` before credentials can reach a new endpoint. Cookies retain their normal domain/path/secure/expiry rules.

The contract binds the stable profile identity, original operation binding, adapter, native resource and permitted read endpoints. Active checkpoints retain its hash. Switching or losing that contract cannot silently continue committed rows. Migrating a partial older job into a newly scoped contract requires a new destination; completed valid jobs can still reuse their stored dataset without network requests.

`session_repair` and `max_session_repairs` support these ArcGIS/Socrata collectors with the same matching-probe, shared-budget and cooldown rules as generic collection. ArcGIS 498/499 HTTP statuses and matching error envelopes inside successful JSON responses trigger authentication repair. Renewal releases the profile lease, verifies the candidate, then resumes the original dataset contract and checks its existing source anchor. Renewed header and parameter values may change; immutable filters, bodies, profile identity and committed records may not.

`job.json` exposes `metrics.native_access` with the adapter, opaque source binding, contract hash and request counts by phase. Counts include all native attempts across a repair invocation; preparation traffic remains in the total request/byte metrics and repair receipts. Parent reports may redact the `session_repairs` key, so inspect child `job.json` and private `session-repair.json` for details.

## Hub extension and remaining integrations

A26 extends this pattern to [Hub repository inventories and sealed exact-file reads](HUB.md), including verified renewal and anonymous CDN handoff. Core ArcGIS layer and Socrata row contracts remain as described above. A29 adds [scoped ArcGIS attachments and relationships](ASSOCIATED-RESOURCES.md); A32 adds [Tableau view/session bindings and verified reader renewal](TABLEAU-ACCESS.md), including binding-preserving inspection/recipe compilation and shared budgets. Arbitrary discovered endpoints are not implicitly authorized. Profiles remain private plaintext under existing filesystem protection. New credential providers, encryption and universal CAPTCHA access remain separate work.

## ArcGIS query tokens and form reads

A28 implements the credential placements identified in the [official Esri request client](https://github.com/Esri/arcgis-rest-js/blob/main/packages/arcgis-rest-request/src/request.ts): `X-Esri-Authorization`, query token parameters, and URL-encoded form parameters. Recognized `token`/`apiKey` parameters are kept in the private profile binding. Exported captured URLs and immutable form templates omit those values. A credential change does not change the operation identity, but still requires the existing preparation/verification workflow before promotion. Source method, form encoding, filters, profile, and native resource remain bound.

Observed form reads at recognized numeric FeatureServer/MapServer layer and `/query` endpoints can enter browser exploration, capture compilation and automatic acquisition. Other form POST endpoints retain their existing restrictions. ArcGIS form recipes use `method: "POST"` with `form_body`, or `body_encoding: "form"` and a captured private `request_ref`. Values must be strings; duplicate or ambiguous query/body parameters fail. A form template cannot silently become a JSON request. POST probes read their encoding from that exact template.

```json
{
  "url": "https://example.org/arcgis/rest/services/Data/FeatureServer/0/query",
  "method": "POST",
  "form_body": {"f": "json", "where": "category='active'", "outFields": "*"},
  "access_binding": "<opaque binding returned by verified preparation>"
}
```

Native metadata, counts, ID inventories and feature requests use form POST for a form source. Credentials are attached at their observed placement only after the exact derived request is validated. Robots reads receive no native token. Redirects stop before replay to another endpoint. Query tokens never enter the form template, and form tokens never become query strings. Filters, ID reconciliation, capped-response handling, second-pass membership checks and resume anchors retain the existing collector behavior.

Run the public, credential-free example:

```sh
.venv/bin/magic-scraper harvest --recipe examples/arcgis-form-states.recipe.json \
  --ignore-robots --out runs/arcgis-form-states
```

It selects object IDs 1–3 from Esri's sample state layer. This checks public form support; protected token rotation is tested with controlled local HTTP/browser fixtures. Neither establishes compatibility with every ArcGIS deployment or identity provider. Referrer-bound tokens, multipart uploads, PBF, OAuth token acquisition, server roots and non-layer services are not new supported contracts in this release.

The original form selection is retained in the collection checkpoint and checked against its recipe/template before a downstream attachment or relationship source is accepted. Historical/versioned selections continue to stop those standalone child collectors; form placement cannot evade that restriction. A29 adds [scoped propagation and automatic associated-job scheduling](ASSOCIATED-RESOURCES.md).

Existing JSON template bytes and GET recipe serialization are unchanged. Existing raw-query-token GET bindings keep their exact old identity; new captures use private rotating parameters. Raw-token legacy jobs do not gain the new rotation contract automatically.

A30 adds a separately signed `arcgis_graph_attachment_v1` descriptor. It binds verified graph/node selection and edge/layer catalog hashes to the original collection and credential operation. It cannot be transplanted to a different graph or service without invalidating its seal. See [graph attachment contracts](ASSOCIATED-RESOURCES.md#graph-node-file-contracts).
