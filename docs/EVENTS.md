# Live event acquisition

V3 can retain browser `EventSource` messages and WebSocket text/binary messages that never reach the DOM. Each message retains its decoded payload, byte count, SHA-256, occurrence order, connection, initiating action where observed, and protocol evidence. JSON parsing preserves large numbers, negative zero and reserved-key objects using the existing faithful record codec. Repeated event IDs remain separate occurrences.

This is a bounded observation of live traffic. `capture_complete` describes whether the configured observation encountered a recorded gap or limit. `remote_completeness` remains `not_established`: a quiet page, ended connection or exhausted UI frontier cannot establish that all historical data was acquired.

## Use it

Use the existing `browser-capture` extra (Playwright 1.61) and an available browser runtime. Obscura also uses the Playwright CDP controller on this governed path; the earlier ungoverned CLI-only rendering fallback is no longer used by discovery. The local V3 environment already has this stack installed.

Save an options file, for example `examples/event-capture.options.json`, then run:

```sh
.venv/bin/magic-scraper explore https://example.com/live \
  --browser auto --event-capture examples/event-capture.options.json \
  --discover-popups --out /absolute/path/live-capture
```

The existing `explore_site` MCP tool accepts the same policy in `request.event_capture`. To acquire resource links automatically, put that exploration request in `AcquisitionRequest.browser_jobs` and call `acquire_discovered_resources` or `magic-scraper acquire-site --spec acquisition.json --out /absolute/path/acquisition`.

```json
{
  "url": "https://example.com/live",
  "browser": "auto",
  "discover_popups": true,
  "event_capture": {
    "window_seconds": 3,
    "max_messages": 100000,
    "max_message_bytes": 2000000,
    "max_total_bytes": 134217728,
    "max_connections": 100,
    "max_active_connections": 8
  }
}
```

The observation window is applied during UI settling; a job can visit several states and connections. Normal request, action, target, byte and wall-clock bounds still apply. `max_connections` bounds the saved journal across resumes; branch admission also counts connection attempts. SSE connections count as active until their browser request ends. WebSocket slots remain reserved until the branch ends because the installed Playwright close-event adapter cannot reliably report all peer closes. This can stop a sequence of short sockets early; increase the explicit active-connection limit for that workload.

## Socket reads and scope

Socket admission is installed before pages execute, including when event capture is disabled. It maps `ws`/`wss` to an HTTP equivalent for exact host/port, profile, private-address, access, robots and budget checks. This mapping does not turn sockets into GET collection recipes. Ordinary browser discovery now uses the capability-checked runtime too: Obscura is preferred in `auto`, and Chromium is used if the required controls are unavailable. Explicit `obscura` fails closed when those capabilities are missing.

Incoming server pushes are permitted within scope. Outgoing application messages are blocked unless an explicit read-only contract matches the endpoint, ordered subprotocol hashes, message encoding, exact payload hash and send count. A message name such as `subscribe` does not establish that it is a read. Use a documented or independently verified read operation. For a page that already sends that exact request, a contract looks like:

```json
{
  "window_seconds": 3,
  "socket_reads": [{
    "url": "wss://example.com/feed",
    "read_only": true,
    "protocol_sha256": [],
    "message_sha256": ["<64 lowercase hex characters: SHA-256 of exact UTF-8 message bytes>"],
    "message_encoding": "utf8",
    "max_sends": 1
  }]
}
```

The contract authorizes forwarding the page's matching message; it does not generate a subscription or retry arbitrary commands. Binary contracts use `message_encoding: "binary"`. Protocol strings and outgoing payloads are represented by hashes in public evidence. A grant applies to the matching endpoint in the isolated browser branch; WebSocket route callbacks do not provide trustworthy frame ownership, so WebSocket provenance explicitly says `target_association: "not_observed"`. SSE rows retain observed CDP frame IDs. Unknown request-start ownership remains explicit rather than being inferred from timing.

Session preparation denies sockets because it has no event-read contract, and reports socket/worker policy notices. Workers are currently blocked by constructor guards before author scripts, with native CDP target controls as a fallback. Worker-dependent data is reported as unavailable. This is not a general hostile-code sandbox or universal worker-network guarantee.

## Saved data and recovery

- `events.sqlite3` atomically stores opening, message, outgoing-hash and end records under the existing UI job lock. Each entry extends a hash chain; the UI checkpoint binds a committed prefix and its counts.
- `event-records.jsonl` exports message envelopes. Text is preserved in `data`; binary payloads use base64. Parsed JSON appears in `record`, with original number lexemes in `numbers`.
- `ui-report.json` records event counts, limits, issues and capture coverage. The result supplies a hashed `artifacts.event_records` receipt.
- Explicit HTTP(S) URLs in parsed messages enter the existing site graph with payload hash, connection, occurrence ordinal and JSON pointer evidence. The acquisition pipeline downloads and parses supported resources. It also recognizes unnamed CSV/TSV downloads from their URL or observed response type through an explicit new reader option; older reader contracts retain their original behavior.

Before reuse, V3 verifies the journal chain, payload hashes, parsed projections, counts, original export receipt, file identity and UI prefix anchor. A changed export or receipt fails before browser work. A missing export can be rebuilt from the verified journal. Valid entries committed after the last UI checkpoint survive a crash; unterminated connections receive `process_interrupted` evidence and mark capture incomplete. Reconnects preserve separate connections and duplicate occurrences. Browser-native `Last-Event-ID` behavior is observed, not promoted into a promise of historical backfill.

Completed local replay can validate after the original profile expires without an HTTP client or login renewal. Fresh and pending work still require valid access; expired pending work is preserved. New capture windows or changed read contracts require a new output generation. Runtime maxima can change, but saved evidence must fit the requested bounds. Optional event fields remain absent from legacy serialized contracts.

## Current limits

Native browser `EventSource` is supported. Streams read through `fetch()` are detected as `streaming_fetch_body_not_captured` and mark the capture incomplete. SSE evidence is protocol-decoded data: comments and raw wire framing are not preserved. WebSocket payloads are decoded text/binary messages, not original network frames. Journal arrival ordinals record observed delivery; they do not imply a global causal order between connections.

Per-message, message-count, payload-byte, connection, link and logical-journal byte limits are enforced. Logical journal limits exclude SQLite overhead and derived export files. Browser callbacks receive a payload before Python can reject an oversized message; these are cooperative memory limits, not an operating-system quota. UI target and request limits bound supporting browser work. Validation deadlines are cooperative and per stage.

Saved payloads are local data artifacts and can contain private source data. Output files use the existing private-directory/file conventions; exact payloads are preserved rather than rewritten as sanitized display summaries.
