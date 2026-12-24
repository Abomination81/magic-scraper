# Browser-created files — a35

Enable `capture_browser_files` to preserve files emitted by an explored page, iframe or popup. This includes HTTP attachments, `blob:` exports and `data:` downloads. The browser performs the page's actual export action; V3 saves the emitted bytes before closing its context.

```sh
.venv/bin/magic-scraper explore \
  https://www.selenium.dev/selenium/web/downloads/download.html \
  --capture-browser-files --max-action-depth 1 \
  --max-browser-files 10 --max-browser-file-bytes 104857600 \
  --out runs/browser-files
```

For automatic acquisition, use `examples/acquisition-browser-files.json` with the existing acquisition command or `acquire_discovered_resources` MCP tool. Set `capture_browser_files: true` on the relevant browser job. `explore_site` exposes the same options. Capture enables popup discovery because files must retain their actual source window. `download_files: false` conflicts with browser-file capture and is rejected.

```sh
.venv/bin/magic-scraper acquire-site \
  --spec examples/acquisition-browser-files.json --out runs/acquired-files
```

## What is saved

- `browser-files.json`: a sealed observation manifest with content hash, byte count, suggested filename, source URL evidence, action, target, profile identity and capture generation.
- `browser-blobs/<sha256>`: original bytes, addressed by their full content hash. Suggested filenames never determine disk paths.
- `site-graph.json`: observed file nodes and action-to-file edges. `ui-report.json` retains the browser state and request evidence.

Repeated bytes share a payload while separate source actions retain separate observations. Blob UUIDs are not replay identities. HTTP URLs remain evidence; a generated file is not silently converted to a downloadable HTTP recipe. Credentials and session state stay in the configured private profile rather than the exported receipt. A download receipt verifies locally saved bytes and UI provenance; it does not establish an independently supplied checksum or HTTP success status. The download API itself does not supply a response status.

Acquisition snapshots the manifest, browser report and original payload. PDF and Parquet signatures select the existing local extractors automatically. Other file types remain available as original files with an explicit `browser_file_preserved_without_automatic_extraction` issue. CSV, spreadsheet and image normalization are not added by this increment.

## Native HTTP download policy

The installed Chromium exposes some native anchor downloads through CDP Fetch without a matching Network request event. Ordinary Playwright routing misses these requests. V3 adds a browser-level Fetch gate for those events and applies the existing host/address, robots, read-request, access and request-budget policy before continuing each request, including redirects. Regular Network-backed requests remain owned by the normal context route, avoiding duplicate request counts.

The gate runs only in V3's isolated runtime. The runtime probes generated-byte capture, native interception and denial before exploration. Automatic selection still tries Obscura first; a browser that cannot satisfy the required capabilities is rejected. Target attribution uses actual browser frame IDs, never URL matching or arrival order. This is policy enforcement for the measured browser path, not a sandbox for arbitrary hostile browser exploits.

## Resume and bounds

| Option | Default | Meaning |
|---|---:|---|
| `max_browser_files` | 100 | Retained observations and per-branch download events |
| `max_browser_file_bytes` | 104,857,600 | Maximum completed payload accepted |
| `max_browser_active_downloads` | 4 | Concurrent capture tasks before stopping the branch |
| `max_browser_download_seconds` | 60 | Time allowed to save a download after its event |
| `max_browser_event_wait_seconds` | 0.5 | Minimum observation interval after an action |

Shared request, captured-byte, run-time and checkpoint limits still apply. File count, size, concurrency and transfer-time limits can increase when resuming. Changing the event observation interval changes the capture contract and requires a new output generation. Completed reuse validates local manifests and payload hashes without opening a browser; it does not check remote freshness.

An interrupted browser export replays its verified UI path and regenerates the file. This is not HTTP Range resume. A successful file remains committed when another emitted file fails. Uncommitted recognized staging files and orphan payloads are pruned under the UI lock. Corrupted committed payloads, altered provenance and changed profile identity are rejected rather than silently reused.

Browser byte limits are checked after the browser saves the file. They are logical acceptance/accounting bounds, not hard temporary-disk, RSS or wire-byte quotas. Transfer timeout starts at the download event, not at the initiating click. Arbitrary delayed scripts, Service Worker/StreamSaver exports, direct filesystem APIs, closed-shadow/canvas controls and unobserved actions still need additional adapters. The download event establishes the owning page, not the exact emitting iframe. Action association records the active observation context; it does not prove arbitrary asynchronous causality.

Core references: [Playwright downloads](https://playwright.dev/python/docs/downloads), [the native routing issue](https://github.com/microsoft/playwright/issues/38585), and [CDP Fetch](https://github.com/ChromeDevTools/devtools-protocol/blob/master/pdl/domains/Fetch.pdl).

## Native response evidence and retries (a40)

Optional `native_downloads` adds HTTP response metadata and durable recovery to this capture path. 429/503 export failures retain their cooldown across restarts, while already committed sibling files remain available. Payload-to-response joins stay conservative. See [NATIVE-DOWNLOADS.md](NATIVE-DOWNLOADS.md).

## Content validation (a44)

New captures always inspect their saved payload, even without native response capture. Login/challenge HTML, format mismatches and uncertain native responses are quarantined per capture. Original bytes remain available; successful sibling files can feed configured readers while the failed browser branch remains partial. Scoped file probes verify the export before explicit renewal/retry. See [BROWSER-CONTENT.md](BROWSER-CONTENT.md) for schema compatibility, inspection bounds and exact recovery behavior.


## Automatic browser-export renewal (a45)

An optional browser-job `session_repair` now performs verified same-profile renewal and targeted replay. See [the contract, limits and example](BROWSER-RENEWAL.md). Older manual preparation/retry instructions remain valid. API `harvest.session_repair` does not configure browser jobs.
