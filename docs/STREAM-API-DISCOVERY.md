# Stream-aware API discovery

Version 3.0.0a52 connects captured browser streams to `api-catalog.json` and the site graph. Enable the existing `event_capture` options; no separate catalog option is required. Fetch/XHR SSE uses `fetch_streams`, and NDJSON/JSON Lines additionally uses `fetch_streams.json_lines` as described in [line streams](LINE-STREAMS.md).

From the V3 project directory:

```sh
.venv/bin/magic-scraper explore https://example.com/report \
  --browser auto --event-capture examples/line-streams.options.json \
  --out runs/report-streams
```

Use the site's actual report URL and its existing scope/access settings. The same options work as `event_capture` on `explore_site` or on an acquisition browser job. Inspect stream entries in `api-catalog.json` using `response_kind == "stream"`; their observed field paths and counts link back to the event journal and raw stream artifacts. `STREAM-API-DISCOVERY` adds no new command or MCP tool. The original page still initiates its requests, including any explicitly contracted read POST.

Each observed connection has its own API operation with `response_kind: "stream"`. It remains distinct from static endpoint candidates and ordinary JSON responses, including those sharing its URL. Different POST bodies, reconnects and capture/profile contexts are not collapsed into one request. A response is marked observed, not independently replay-validated.

The `stream` descriptor includes protocol, connection, capture-context hash, available original URL/body hashes, target/frame/action evidence, status, journal ordinal range, observation hash, end reason and available response byte count/hash. `request_identity` states whether both URL and body hashes, only a URL hash, or only the endpoint were retained. It does not grant access or supply a missing private request template. Cookie/header values are not added to the descriptor.

`record_count_observed` and `stream.json_values` count successfully parsed JSON messages, including null, false, zero, arrays, scalar values and valid JSON control messages. They are not unique entity counts or remote dataset totals. Separate counters retain non-JSON text, binary messages, preserved blank lines and sent messages. Repeated records remain repeated observations. A valid JSON Lines EOF-only record is counted only after the original journal commits it.

`response_fields` and `populated_fields` use JSON Pointers into observed message values. Tagged number/object representations preserve original JSON field names. Summaries retain at most 128 field paths, paths of at most 512 characters, depth six and 10,000 visited values per message. `field_summary_truncated` explicitly reports an exceeded bound. These are observed paths, not a complete schema. The existing API operation budget also bounds retained connections; `stream_catalog_operation_limit` reports omissions.

The catalog derives from the validated event journal and raw stream projections. Its checkpoint retains the original journal prefix; restore recomputes summaries and checks counts, fields, hashes and graph evidence. Re-export does not double-count. A newer committed suffix can remain separate from an older saved summary until the next successful projection. Original `event-records.jsonl` and raw stream bytes remain authoritative.

The generic collection compiler rejects stream operations. Use their saved event artifacts or the original browser capture contract. Discovery imports and automatic frontier generation do not schedule a new HTTP request merely because a stream observation appears in the catalog. Independently discovered GET candidates retain their own behavior; this is not global request deduplication.

Normal API operations omit the new `stream` field, preserving existing serialized identities and sealed POST captures. Resuming a saved UI exploration can refresh its derived catalog locally after validation. Completed parent acquisition reuse continues to return its original pinned snapshots without silently rewriting historical reports.

`source_complete` describes only the observed response when that fact was captured. It may be false or unknown, and never establishes remote-history or whole-site completeness. Framing failures and unfinished suffixes remain explicit. Generated-document event/file networking and worker capture retain their existing limitations.
