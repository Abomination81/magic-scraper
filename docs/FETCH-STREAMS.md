# Fetch and XHR event-stream acquisition

Version 3.0.0a50 adds optional capture of `text/event-stream` responses consumed through `fetch()` or XMLHttpRequest. Native EventSource and WebSocket capture remain available through [event capture](EVENTS.md). V2 is unchanged.

```json
{
  "window_seconds": 5,
  "fetch_streams": {}
}
```

Pass this object as `event_capture` to `explore_site` or a browser job in `acquire_discovered_resources`. The CLI accepts the same options file:

```sh
.venv/bin/magic-scraper explore https://example.com/report \
  --browser auto --event-capture examples/fetch-streams.options.json \
  --out runs/report-stream
```

The existing scope, robots, request, profile and read-only POST rules still apply. A streaming response does not authorize a POST. Configure `allowed_read_posts` on the browser request for an endpoint already established to be a read operation. Capture observes that original request; it does not repeat the POST or issue an automatic reconnection. Existing static discovery can independently probe a discovered GET candidate, so one browser capture is not a promise of one GET across an entire acquisition workflow.

## What is retained

- `event-records.jsonl` contains framed events with exact decoded message text, faithful JSON projections, SSE event names/IDs and occurrence order. Repeated IDs remain separate occurrences.
- `event-streams/*.bin` contains the original accepted **content-decoded response bytes**, including the UTF-8 BOM, comments, delimiters, invalid UTF-8 and undispatched trailing fragments. These are not compressed wire bytes. Each artifact has a size and SHA-256 receipt and is pinned by the acquisition pipeline.
- `events.sqlite3` commits each byte chunk and its derived messages in one transaction. It binds chunk sequence, parser-state digest, byte hash, original event journal anchor and message ordinals. A failed write cannot advance the parser past its committed bytes.
- Provenance includes the actual Fetch and Network request IDs, frame and target IDs, method, request-body hash, response status, selected response headers, connection and UI action. Message envelopes retain chunk and event position within that chunk. No URL-based target guess is used.
- Explicit HTTP(S) URLs in parsed message JSON enter the resource frontier. Existing acquisition can download and extract a stream-only CSV or other supported resource.

SSE framing follows UTF-8 replacement decoding, one initial BOM, CR/LF/CRLF, comments, optional single spaces, joined `data:` lines, persistent IDs, ignored NUL IDs and ASCII-digit retry fields. EOF does not dispatch an unfinished event. Retry fields are observations, not an instruction to reconnect. Application markers such as `[DONE]` do not prove dataset completeness.

## Browser observation

The collector attaches to native page/iframe targets early and enables network observation before releasing its debugger-start pause. The existing Fetch gate pauses response headers long enough to enable `Network.streamResourceContent`, then releases the original response to the page. The buffered prefix precedes subsequently observed byte chunks. Page `fetch` is not replaced, and response bodies are not taken away from their consumers.

The installed Chromium runtime needs a separate flat CDP connection for early popup targets. Fetch capture starts its isolated browser with an ephemeral debugging port bound to loopback; the endpoint comes from that browser's own temporary profile. The browser and endpoint close with the runtime. `websockets>=17.4,<18` is declared in the `browser-capture` extra; version 17.4 was already installed during development. Other workflows keep their existing launch settings. Obscura is attempted through the existing capability selection; unsupported native functionality produces a fallback or explicit failure according to the requested browser mode.

Late page attachment was insufficient for a popup's first fetch. Waiting for `Network.enable` while its first navigation was paused also produced a circular wait. Those failed approaches remain documented experiments. A completed `Network.getResponseBody` text fallback was rejected because it changed an actual UTF-8 fixture into mojibake. Unsupported observers produce a coverage issue instead of a guessed reconstruction.

## Limits and replay

`fetch_streams.line_bytes` and `event_bytes` define the framing contract. Defaults are 65,536 bytes per decoded line and 2,000,000 bytes per event buffer. Changing them requires a new exploration generation.

Runtime ceilings include `max_chunk_bytes` (65,536), `max_chunks` (100,000), `max_bytes` (128 MiB), `max_storage_bytes` (256 MiB), `max_pending_bytes` (4 MiB), `max_pending_events` (128) and `max_observer_seconds` (5). Existing event/message, browser request/time, profile-expiry and shared connection limits also apply. Raising runtime ceilings preserves identity; saved data must still validate against the new bounds.

Fetch response type is known only after headers arrive. Its shared stream-connection limit governs capture admission at that point; it does not prevent that original HTTP request from reaching the server. Native EventSource and socket admission retain their existing earlier gates. Captured response bytes count once toward browser traffic accounting; parsed messages have a separate storage/payload budget.

Replay reconstructs framing from the byte journal and verifies message projections, parser state, counters, original UI anchors and export receipts before browser work. Committed suffixes survive older UI checkpoints. Interrupted connections end explicitly without resuming the old TCP stream. Missing raw exports can be rebuilt from their original prefix receipts; changed files, receipts and journals are rejected. Completed local captures also replay after profile expiry without creating an HTTP client or renewing credentials.

Limits are cooperative. A native transport may have received a large chunk before Python rejects it; Python, browser, driver, SQLite and exported-file memory/storage are distinct. Incomplete framing, missing observation, oversized payloads, target loss and failed responses remain explicit. Worker networking is still unsupported and governed by the existing worker policy. These observations do not establish complete remote history, all hidden site states, or a hostile-page sandbox.

Generated `about:blank` documents populated through `document.write` have a measured Chromium interception gap. Plain popup discovery now captures their API responses through native admission, but event/file capture retains its existing correlation path and reports `generated_document_network_capture_unavailable` for these targets. The HTTP popup and iframe cases tested here do not establish generated-document stream capture. See [target discovery](UI-TARGETS.md).

## Verification

The current focused tests cover exact fast and split UTF-8 bytes, gzip, GET/declared POST, redirects, popup/same-process/process-isolated iframe ownership, byte/line/pending limits, transaction rollback, crash suffixes, tampering, binary export reconstruction and expired-profile replay. A real MCP run retained **10,003 ordered popup records from one read POST**, exported **696,936 decoded bytes**, acquired a stream-only CSV and parsed one row. MCP and CLI replay issued zero new requests. The production framer matched native Chromium EventSource on **75 cases**, **4,395 two-chunk splits** and single-byte delivery.

See [the browser capture tests](../tests/test_fetch_stream_capture.py) for local fixture coverage.

Design references: [WHATWG SSE](https://html.spec.whatwg.org/multipage/server-sent-events.html), [CDP Network](https://github.com/ChromeDevTools/devtools-protocol/blob/master/pdl/domains/Network.pdl), [CDP Target](https://github.com/ChromeDevTools/devtools-protocol/blob/master/pdl/domains/Target.pdl), [Azure fetch-event-source parser](https://github.com/Azure/fetch-event-source/blob/main/src/parse.ts), and [Hugging Face TGI streaming](https://github.com/huggingface/text-generation-inference/blob/main/docs/source/conceptual/streaming.md). Upstream examples informed the design; no model or paid service was run.
