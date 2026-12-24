# Read-only POST and GraphQL collection — 3.0.0a6

V3 can turn a captured record-bearing JSON POST into a durable collection job. It retains the actual request body privately, advances only the selected pagination fields, and applies the existing key, count, field, error, loop, and resume-anchor checks. GET job identities remain compatible with a3–a5.

A8 additionally recognizes supported SODA3 SELECT bodies at Socrata query endpoints without the generic `--read-post` declaration. Its platform adapter rebuilds keyset queries and owns pagination; [SOCRATA.md](SOCRATA.md) documents that separate contract. The generic/GraphQL rules below remain unchanged. Exported request examples now omit SoQL SELECT documents as well as GraphQL documents.

## Capture, compile, collect

```sh
magic-scraper explore https://your-site.example/catalog --out runs/catalog
magic-scraper compile-api runs/catalog/api-catalog.json \
  --operation OPERATION_ID --out runs/recipe.json
magic-scraper harvest --recipe runs/recipe.json --max-pages 2 --out runs/dataset
magic-scraper harvest --recipe runs/recipe.json --out runs/dataset
```

Select an observed GraphQL query operation from the catalog. For another JSON POST, configure its exact endpoint with `explore --allow-read-post URL` and separately compile with `--read-post`. MCP equivalents are `compile_api_recipe(operation, allow_read_post, requests_dir)` and `harvest_api(request, output_dir)`.

Capture also works through browser actions in `discover`/`apis` and supported HAR imports. A successful record-bearing JSON response is required for a private template. Static JavaScript URLs, redacted body examples, and error responses alone do not provide a replayable body.

Default private storage is `.magic-scraper/requests`. Supply the same absolute `--requests-dir` to capture, compilation, and collection when using another location. The recipe contains `request_ref`, a SHA-256 reference; the private file must remain available. A changed or missing template is an error. The catalog stores the latest successful variant per operation, while UI network records preserve their corresponding references.

## Explicit request bodies

A direct recipe can supply `method: "POST"` and `json_body` instead of `request_ref`. Ordinary JSON POST requires `read_only: true`. GraphQL requires a valid, unambiguous selected query operation, using `operationName` where needed. Selected mutations and subscriptions are rejected even when `read_only` is true.

For CLI body files:

```sh
magic-scraper harvest https://your-site.example/api/search \
  --method POST --json-body request.json --read-only \
  --row-path /results --key /id --out runs/search
```

The body must be a JSON object no larger than 200 KB. A body file can contain sensitive values; keep it private. [The public Countries example](../examples/countries-graphql.recipe.json) contains only a public query and can be run directly with `harvest --recipe`.

## Pagination contract

| Shape | Inference and controls |
|---|---|
| JSON offset/page | Integer `offset`/`skip` or `page`/`pageNumber` at the body root or under `/pagination`. Multiple candidates require explicit `pagination` and `page_body_path`. |
| JSON cursor | A recognized response cursor and a unique existing body `/cursor`, `/after`, or `/pagination/cursor`; otherwise set `cursor_body_path`, `next_path`, and optional `has_more_path` explicitly. |
| GraphQL connection | The selected query AST identifies `after: $variable` and optional `first: $variable`, following aliases/fragments. The chosen record path disambiguates connections. Standard sibling `pageInfo.endCursor`, `pageInfo.hasNextPage`, and `totalCount` provide continuation/count evidence. |
| Rows | `edges` with `/node`, `nodes`, or an explicit `row_path` and `item_path`. Multiple plausible record arrays require an explicit path. |

Page/offset collection starts at 1/0 unless `start` is set. Cursor collection clears the observed cursor to null so a captured middle page does not masquerade as a complete collection. Null must be a valid first-page value for that API. Aliased metadata, literal cursor arguments, nonstandard connection arguments, backward pagination, or ambiguous bindings require a compatible explicit recipe or later adapter work.

`page_body_path` and `cursor_body_path` identify mutable position fields. For GraphQL, body pagination paths must be under `/variables/`; the operation document cannot be used as a cursor slot. Other body fields, including filters and sort order, are checked against the original template before each request. The observed body page size is preserved. `limit_body_path` records that binding, but `page_size` does not override POST body limits in this release. To change a body limit, create a new explicit body/recipe and job.

POST continuations stay on the original URL and change the selected body position. Next-URL and Link modes are unsupported for POST. Redirects stop with `post_redirect_requires_new_recipe`; V3 does not forward the body to another URL or rewrite the request to GET.

## Durability and evidence

Each page's records, hashes, and next body commit together in SQLite. Request identity includes the body, so repeated use of one endpoint does not collapse distinct pages or unkeyed rows. A forced-process-kill test verifies resume from the last committed body position. Resume replays the saved first-page body and checks the anchor before advancing.

Any GraphQL `errors` envelope stops collection, including a response with partial `data`. Missing/ignored cursors, contradictory totals, changed fixed filters, changed records, and template tampering stop with explicit reasons. Declaring a JSON POST read-only or parsing a GraphQL query is a request contract, not proof that a custom server implementation has no side effects.

Private templates are atomic, content-addressed JSON files with owner-only Unix permissions, in an owner-only directory. They are **not encrypted**. The job database also contains raw request bodies needed for replay. Catalogs and reports redact common credential fields and omit GraphQL documents; they do not export the pending body. Arbitrary business payloads and collected records may still contain sensitive data.

The profile bridge supplies scoped cookies and observed headers. It does not automatically refresh tokens embedded in request bodies. Prepared browser access, a successful collection, or a matching source count does not prove remote account identity, UI/API parity, whole-site coverage, or a consistent source snapshot.

Unsupported formats include form/multipart POST, GraphQL batching, persisted-query hashes without documents, subscriptions, WebSocket/SSE streams, and automatic schema introspection/query generation. Runtime discovery probes remain GET-only; POST replay occurs through the collection workflow.
