# Declared event API discovery

Version 3.0.0a53 discovers AsyncAPI 2.6.x and 3.0.x/3.1.x documents and adds their channels, operations, messages, servers, replies and schema summaries to the site map. This complements the observed traffic catalog introduced in a52.

A declared interface can reveal a parameterized channel or reply path before browser traffic uses it. Its schemas describe possible messages; they do not establish that any records were downloaded. V2 `subscribe` means the documented application sends messages and `publish` means it receives them. V3 `send`/`receive` uses that same application perspective. These directions do not instruct the scraper to send commands.

## Use the existing discovery tools

Run discovery against a site or directly against its JSON/YAML declaration:

```sh
.venv/bin/magic-scraper discover https://publisher.example/asyncapi.yaml --out runs/event-interface
```

Replace the example address with the actual publisher URL. Linked descriptions, including `rel="service-desc"` and `rel="service-doc"`, ordinary page links, explicit seed URLs, JavaScript-discovered GET probes, embedded JSON declarations, browser JSON/YAML responses, and imported HAR responses are inspected. No extra conventional endpoint guesses were added. Existing request, host, response-byte and robots policies still apply.

The MCP entry points remain `discover_site`, `discover_apis`, `explore_site`, `discover_resource_frontier` and `acquire_discovered_resources`. Discovery summaries include declared document/channel/operation counts. Read the exported `event-catalog.json` for complete retained declarations; ordinary API previews remain the HTTP operation catalog. A known declaration response is application metadata and cannot compile into an ordinary record collection.

For resumable discovery, put the site URL or declaration URL in a normal `FrontierRequest` spec:

```sh
.venv/bin/magic-scraper crawl-resources --spec frontier.json --out runs/event-frontier
```

Completed frontier and browser runs reuse validated local state without requesting the document again. Missing source exports can be rebuilt from retained text. Changed source artifacts or altered checkpoint projections fail validation.

## Artifacts and evidence

| Artifact | Contents |
|---|---|
| `event-catalog.json` | Bounded normalized contracts and explicit unresolved/omitted reasons |
| `event-documents/<sha256>.json` or `.yaml` | Retained decoded response text, encoded as UTF-8, with a hash and byte receipt |
| `site-graph.json` / `site-map.html` | Document, server, channel, operation, message, reply and schema nodes, connected by declaration evidence |
| `api-catalog.json` | HTTP candidates and observations, plus existing captured-stream operations; declarations do not contribute dataset rows |

The document node is observed; its child entities remain candidates with a `declared` descriptor. Each entity retains its occurrence pointer, resolved definition pointer and source-text hash. Two channel IDs with the same address stay separate. Unknown addresses remain unknown. Missing operation message selection means all messages in that channel; an explicit empty list means none. Reply channel/message edges remain separate from the original request operation.

Schema summaries keep property names, required-in-parent and nullable markers, alternatives, source pointers and `path_segments`. These segments distinguish literal `*` or numeric properties from array selectors even when their display paths look alike. Unsupported schema formats remain visible. The full source remains available when the bounded summary omits details.

Original text is retained as base64 inside the local graph/checkpoint and exported privately as a text file. The normalized catalog omits that base64 field. This represents decoded response text, not original compressed wire bytes or arbitrary source encodings. Browser network evidence and available response hashes remain separate from the text hash. Do not treat these local files as a sanitized public document export.

## Limits

- Maximum source text: 2,000,000 UTF-8 bytes, 100,000 decoding nodes and 64 nesting levels. Duplicate or non-string mapping keys, YAML aliases, custom tags and nonfinite numbers are rejected. Plain `on`/`off` and date-like YAML values remain strings rather than implicit booleans or dates.
- Maximum 2,000 entities per document, bounded by the remaining 10,000-node discovery graph; 4 MB of serialized entity summaries, 8,000 relations, 2,000 reference records and 512 issue records. The existing `max_operations` also limits declared operations across documents. Omission counters represent encountered limits, not an exact census of the unvisited remainder.
- Local references only, with URI-fragment decoding, JSON Pointer escaping, cycle detection, 32 reference hops and 10,000 resolution steps. External references are reported without fetching them.
- Schema summaries: 128 rows per schema, depth eight and 20,000 visits across a document. They are descriptive summaries, not a full AsyncAPI/JSON Schema validator. Constraints not summarized remain in the source.
- Traits are preserved separately with useful metadata/header schemas. They are not flattened into a claimed effective schema. Parameter names, security declarations and protocol bindings are metadata; no credentials or server URLs are inferred from them.
- Reading a declaration does not connect to its servers, subscribe to channels, emit messages, install webhooks, follow example URLs or download schema examples as data. Existing captured SSE/WebSocket/fetch stream workflows remain the path for observed messages.

The three reviewed upstream examples are saved documentation, not live validations of those services. They contain nine channels and seven operations, all recovered by this version. They also exercise same-address channels, request/reply declarations, HTTP binding metadata and multi-format payload schemas.

## Sources

Semantics were checked against the saved [AsyncAPI specification](https://github.com/asyncapi/spec/blob/master/spec/asyncapi.md), [version 2.6 specification](https://github.com/asyncapi/spec/blob/v2.6.0/spec/asyncapi.md), and official [Gitter](https://github.com/asyncapi/spec/blob/master/examples/gitter-streaming-asyncapi.yml), [Kraken](https://github.com/asyncapi/spec/blob/master/examples/kraken-websocket-request-reply-multiple-channels-asyncapi.yml), and [Gemini](https://github.com/asyncapi/spec/blob/master/examples/websocket-gemini-asyncapi.yml) examples. The moving-branch specification snapshot identifies itself as 3.1.0; it is not a claim about the latest stable release.
