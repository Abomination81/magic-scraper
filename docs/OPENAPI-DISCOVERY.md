# OpenAPI interface discovery

V3 discovers OpenAPI 3.0.x and 3.1.x declarations from linked or seeded JSON/YAML documents, embedded JSON, JavaScript GET responses, browser responses, and imported HAR recordings. YAML filenames also work when servers return `text/plain`. It records referenced paths, operation-specific servers, webhooks, callbacks, schemas and response links in the site map.

```sh
.venv/bin/magic-scraper discover https://your-site.example --out runs/site
.venv/bin/magic-scraper apis https://your-site.example/docs/openapi.yaml --out runs/api-description
```

The existing `discover_site`, `discover_apis`, `discover_resource_frontier` and `acquire_discovered_resources` MCP tools use the same importer. There are no additional required packages or new MCP tool registrations.

## What the map contains

- A document node with source URL, decoded text hash, version, status and explicit unresolved issues.
- Path Item occurrences and HTTP operations, including operations behind local references. Reusing a component at two paths keeps two occurrences and their common definition pointer.
- Operation → path → root server precedence, relative server URLs, server variables and declared defaults. Required parameters merge by `(name, in)`; operation-level declarations override the matching path-level parameter.
- Webhook Path Items and callback operations, their provider-to-consumer direction, trigger relationships, runtime expressions, request bodies and responses. A webhook name is retained as a name, not converted into a URL.
- Response Link relationships to uniquely identified operations, with literal or expression parameter bindings and source pointers for optional request-body/server overrides.
- Bounded schema summaries with real source pointers, branch information, required fields, read/write annotations and typed property/array paths. OpenAPI 3.0 and 3.1 reference and nullable semantics are handled separately.

Concrete ordinary GET operations can enter the existing probe and collection workflow. Required path, query, header or cookie parameters remain unresolved until values are available. The importer does not execute callback expressions, invoke webhooks, submit subscription requests or treat examples as downloaded records. Declaration HTTP responses are application metadata and cannot compile into generic record collection recipes.

## Artifacts and replay

`openapi-catalog.json` contains the normalized declarations. `site-graph.json` and `site-map.html` connect them to the rest of the site. `openapi-documents/<text-sha256>.json` or `.yaml` preserves the decoded source text as UTF-8, with byte and hash receipts. These files do not preserve original compression or arbitrary wire encodings.

Source text is retained inside local checkpoints; the catalog omits that encoded text. Exports use private file permissions. A missing export can rebuild from the checkpoint, while an altered export is rejected. UI/frontier restoration reconstructs the declaration projection and checks its nodes, relationships and source evidence before further browser or network work. Acquisition includes these files in its artifact receipts.

Existing AsyncAPI snapshot structure is unchanged. OpenAPI and AsyncAPI share the request's declared-operation budget. Reports without OpenAPI documents omit the new catalog field. Existing static Swagger 2.0 path discovery remains in place; the new reference-aware catalog does not implement Swagger 2.0 or OpenAPI versions outside 3.0/3.1.

## Limits

This is a bounded interface index, not a complete OpenAPI/JSON Schema validator or a claim that a declared endpoint is reachable. A `declared` status means the projection reported no importer issues; it does not establish complete specification validity.

External references, schema resource rebasing through `$id`, dynamic schema references, unsupported schema dialects, conflicting Path Item reference siblings and ambiguous Link targets remain explicit unresolved issues. Server URLs containing query strings or fragments are retained without inventing a request URL. Link-specific server overrides are supported by the current candidate; request-body binding remains unresolved. See the response-Link guide for its narrower execution rules.

The source limit is 2 MB with bounded nesting and nodes. Per-document limits include 2,000 entities, 4 MB of projected metadata, 8,000 relationships, 10,000 reference steps, 2,000 retained reference edges, 32 reference hops, four nested callback levels and 128 fields per schema summary. Other response, graph, operation and request budgets still apply. Truncation is reported. Strict YAML rejects aliases, custom tags, duplicate keys, non-string mapping keys and nonfinite numbers.

See [response links](RESPONSE-LINKS.md) for binding declared operations to observed responses and [missing-resource recovery](ERROR-LINK-RECOVERY.md) for 404 and 410 responses.

References: [OpenAPI 3.1.1](https://github.com/OAI/OpenAPI-Specification/blob/main/versions/3.1.1.md) and [OpenAPI 3.0.3](https://github.com/OAI/OpenAPI-Specification/blob/main/versions/3.0.3.md). Saved bytes and Git blob IDs identify the reviewed versions; these URLs are not claims about the latest release.
