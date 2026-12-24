# Discovering API paths from observed responses

V3 can now join an observed HTTP response to its OpenAPI response Link and derive the next GET or download URL. For example, an export response containing `{"filename":"catalog.csv"}` can bind `$response.body#/filename` to a declared `/files/{name}` operation under `/downloads`. The resulting `/downloads/files/catalog.csv` enters the existing acquisition pipeline and CSV reader. This works when the API description arrives after the response.

Use the existing `discover_site`, `discover_apis`, `discover_resource_frontier`, and `acquire_discovered_resources` tools, or their CLI commands. No new service, dependency or MCP registration is required. Set `delimited.header` to `first_row` when the acquired CSV has a header. The CSV reader retains positional fields and the original header separately.

## Binding rules

The observed method, origin and path must identify one ordinary HTTP operation. Concrete paths take precedence within one description; overlapping descriptions remain ambiguous. Response selection uses an exact status first, its `NXX` range second, then `default`. An exact response without Links does not inherit a range's Links.

Supported values include `$url`, `$method`, `$statusCode`, request path/query/header values, request/response JSON body pointers and response headers, plus embedded expressions. Request parameters must be declared. Missing values remain different from null, false, zero and empty strings. JSON numbers retain their original decimal/exponent spelling. Request path/query/header values are observed wire strings; this feature does not infer schema-based coercions.

Targets require a uniquely resolved ordinary GET operation and a complete indexed request contract. Unresolved parameter/request-body references, duplicate identities and malformed parameter arrays cannot silently discard required inputs. Parameter names may be qualified by location. Scalar path values use `simple` serialization and scalar query values use `form`; path slashes, percent signs, Unicode, braces and query/fragment delimiters are encoded as data. Supported Link server overrides take precedence over the target server.

Automatic requests still use the existing host, robots, access, write-path, depth, request and byte policies. The API probe loop can follow newly derived operations within those bounds. Downloads enter the established file queue; callbacks, webhook deliveries and write methods are not executed by Link binding. Turning API probing off retains discovery evidence without scheduling these derived URLs.

## Evidence and replay

The map connects observed exchange → evaluated Link → resolved resource. Each binding identifies its original set of known contracts, source exchange and declared target. Frontier parsers carry this evidence between resources; browser checkpoints retain it between runs. Restore recomputes binding results and rejects changed source files, summaries, results or missing lineage before further work.

Bounded exchange evidence is stored privately under `<requests_dir>/openapi-exchanges`, or the V3 default `.magic-scraper/requests/openapi-exchanges`. Public graphs contain references, hashes and summaries rather than the captured response bodies. Credential-named body fields and headers are removed from this projection; excluded array positions remain explicitly unavailable rather than becoming observed null values. Credential-bearing URLs and values require a future scoped binding mechanism. Existing data collection and its credential handling remain available.

Keep this private evidence directory with the workflow: pending joins and UI/frontier replay require it. The current export bundle does not embed these exchange files. Files use content hashes and private permissions; the body hash describes decoded response text encoded as UTF-8, not compressed wire bytes. The exchange inventory is bounded by 1,000 entries, the operation budget, 20 MB and the configured total-byte budget. Individual JSON bodies are limited to 2 MB, 64 levels and 100,000 tokens. Other graph and checkpoint limits still apply.

Unsupported optional bindings remain visible as unresolved evidence. They do not leave an otherwise completed acquisition perpetually pending. Actual budget exhaustion remains a limit on coverage.

## Current limits

Array/object/null parameter serialization, GET request-body binding, target header/cookie bindings, sensitive-value bindings, external references and unresolved server variables remain explicit. Multiple placeholders within one path segment are ambiguous. This does not implement full OpenAPI schema validation or discover undeclared APIs from guesses. The reader also admits supported 404/410 relationships through the existing request gates; see [missing-resource recovery](ERROR-LINK-RECOVERY.md). Other error responses remain excluded.

See [the response link tests](../tests/test_openapi_link_discovery.py) for regression coverage.
