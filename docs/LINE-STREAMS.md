# Browser NDJSON and JSON Lines streams

Version 3.0.0a51 adds optional line-delimited JSON capture to the existing Fetch/XHR stream observer. It retains API records and resource links that a page consumes without displaying them.

```json
{
  "window_seconds": 5,
  "fetch_streams": {
    "json_lines": {}
  }
}
```

Pass this as `event_capture` to `explore_site` or a browser job in `acquire_discovered_resources`. For the CLI:

```sh
.venv/bin/magic-scraper explore https://example.com/report \
  --browser auto --event-capture examples/line-streams.options.json \
  --out runs/report-lines
```

The existing HTTP scope, access profile, robots, request budgets and declared read-only POST rules apply. Capture observes the original page request. It does not repeat a POST to retrieve a completed body. Native target attachment, response-header interception and raw byte exports follow [Fetch stream acquisition](FETCH-STREAMS.md).

## Format selection and values

The default MIME mapping is `application/x-ndjson` → `ndjson`, and `application/jsonl` → `jsonlines`. The latter media type is a convention, not a registered standard asserted by this implementation. Parameters such as `charset=utf-8` do not change the selected base MIME type. Text is strictly UTF-8.

`json_lines.mime_types` can declare other lowercase MIME types and their format. An ordinary `application/json` response is not treated as newline-delimited JSON unless explicitly mapped. `text/event-stream` remains reserved for the existing SSE codec. With `json_lines` omitted, old a50 serialization and interpretation remain unchanged.

Every line is one JSON value. Objects, arrays, strings, numbers, null, false and zero are retained. Exact large numbers, negative zero and decimal/exponent spelling use the existing faithful numeric representation. Duplicate keys, nonfinite literals, invalid UTF-8 and malformed JSON produce explicit framing failures; original accepted bytes and earlier complete records remain available.

## Delimiters, EOF and leniencies

Both formats accept LF and CRLF. The strict NDJSON contract requires a final line delimiter and rejects embedded literal CR/LF inside a JSON text. JSON Lines can emit one valid unterminated final line when the native observer reports that the response ended. Window expiry, target loss, request failure, missing byte evidence and process interruption do not promote a tail into a record. A known response-length mismatch prevents EOF finalization.

BOM and blank lines are rejected by default. Explicit `bom: "allow"` permits an initial UTF-8 BOM; the parsed payload omits it while the original raw bytes and line hash preserve it. `blank_lines: "preserve"` retains blank physical lines as message evidence with `parse_status: "blank_line_preserved"` and no `record` field. A real JSON null has a `record` field whose value is null. Message counts include preserved blank lines.

## Artifacts and replay

- `event-records.jsonl` contains exact interpreted payload text, faithful JSON projections, number lexemes, request/frame/target/action provenance and a `json_line` source descriptor with physical line number, byte range and original line SHA-256. Protocol is `fetch_ndjson` or `fetch_jsonlines`.
- `event-streams/*.bin` retains accepted browser-decoded response bytes, including rejected and unfinished suffixes. These are not original compressed wire bytes. Existing acquisition pins the raw artifacts and follows explicit HTTP(S) resource links found in parsed records.
- The SQLite journal commits each raw chunk and all its derived messages atomically. A JSON Lines record derived at EOF commits with the connection end in a separate atomic terminal transaction. Failed writes cannot leave a committed final record without its terminal evidence.
- Validation reconstructs the selected codec from original raw bytes, checks line positions, parser state, projections, original journal anchors and artifact hashes. It also checks terminal-only records. Raw-prefix exports stay immutable even when EOF adds a record without adding bytes.
- Completed captures retain existing local replay after profile expiry. Interrupted connections preserve their raw suffix and close explicitly; they do not resume a previous TCP response or infer an unobserved EOF.

`source_complete` describes the observed response and its framing. It does not establish full remote dataset history, all server records, or all website states.

## Bounds

`json_lines` framing defaults are `line_bytes: 2000000`, `depth: 64`, `tokens: 1000000` and `token_bytes: 1000000`. BOM, blank-line, MIME and all these parsing choices are part of stable interpretation identity. Changing them requires a new exploration generation.

Raw chunk, pending-byte, connection, observation-time, event payload and storage ceilings remain those of `fetch_streams` and `event_capture`. The event message ceiling can reject a record smaller than the configured line ceiling; both bounds apply. Limits are cooperative and distinguish Python, browser, SQLite and output-file memory/storage.

Generated `about:blank`/`about:srcdoc` networking with event/file capture retains the explicit a50 limitation. Ordinary HTTP popup and iframe capture is supported by the shared observer; worker capture remains unavailable. These boundaries are reported instead of claiming complete capture.

Primary format references: [NDJSON specification](https://github.com/ndjson/ndjson-spec/blob/master/README.md) and [JSON Lines](https://jsonlines.org/).
