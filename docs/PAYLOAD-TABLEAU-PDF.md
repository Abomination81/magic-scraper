# Magic Scraper v3: payload tracing, Tableau coverage and PDF efficiency

Updated 2026-11-02. This addendum records measured results and the next implementation work. The verified installed baseline is a58; its 2,086 passing tests and 17 optional live skips are retained in the a58 build report. Experimental capabilities below are identified separately.

## Follow the displayed result back to its request

The browser should first establish what data it already holds, where the data came from, and what retrieval contract it can reproduce. The preferred order is existing structured response/application data, an available bulk export, a verified direct API reader, interface navigation, then OCR for otherwise inaccessible pixels. Pagination is needed when additional records remain on the server; it need not mean clicking through the website.

On the supplied Montana Tableau workbook, a live experiment captured a reader's request, response and 16 JavaScript initiator frames. An independent HTTP client then repeated that exact public-session read. It returned status 200 and a **byte-identical 137,620-byte response containing the same 500-row page**. The current reader advertises 55,127 rows across 111 pages. This is a successful direct-read sample, not a fresh full-dataset collection.

The browser established the public session and reader first. This does not prove browser-free session creation, that expired sessions can be reused, or that every Tableau endpoint shares this protocol. The experiment copied no credential values into reports. The observed endpoint, method, request-body hash, response hashes and script locations were recorded privately.

The production upgrade should preserve a chain from source page/interaction to request, script call site, response, decoded fields and acquired rows. Store original bytes alongside decoded observations. Reuse existing scoped sessions, read-request declarations, time/byte limits and durable request templates. Distinct filters and POST bodies must remain distinct. A script reference is a candidate interface until an actual response verifies it. Binary data needs an identified codec/schema; arbitrary bytes do not establish their meaning.

## Montana: rows, fields, aggregation and selections

Target: [Find an Employer](https://tableau-ext.mt.gov/t/DOA/views/FindAnEmployerW3P/FindAnEmployer).

The earlier verified v3 collection acquired all **55,127 selected summary rows** and reconciled 111 pages against another reader. The fresh interface inventory still returns these 12 summary columns:

- Business Name and Workforce Area.
- ATTR(Address), ATTR(Business Description), ATTR(City).
- ATTR(Contact First Name), ATTR(Contact Last Name), ATTR(Contact Title).
- ATTR(Phone Number), ATTR(Telephone Number).
- AVG(Latitude), AVG(Longitude).

That establishes coverage of one selected summary interface. It does not establish all fields in every export or all underlying records. Fresh underlying-table and datasource-table enumeration returns permission errors. The published State parameter currently selects native `30`, alias `Montana`; other selections are separate contexts.

The inventory also exposes filter attributes absent from these rows. Complete observed domains include 56 counties, 407 `NaicsCode5` choices, 389 ZIP codes and 21 coarse industry categories. These are domain-choice counts, not employer totals. NAICS includes a distinct null choice. Existing exact categorical partitioning can use these observed values instead of guessing digit prefixes, but its relevant-domain and selection checks must still pass.

The next local audit should report four independent questions: whether all advertised rows were retrieved, which fields each interface returns, what one row represents, and which filters/parameters were active. It should preserve original captions and field IDs. `ATTR` and `AVG` are aggregation evidence. Equal row counts or matching business names do not prove that two CSV/data exports are interchangeable. The prior reconciliation found 3,028 business-name groups with differing contents, so name-only merging would lose distinctions.

When a missing attribute can only be observed through a verified filter context, attach that membership as selection provenance. Do not manufacture a publisher-returned column. Collect another export or provider only after observing and verifying its own schema, selection, row limits and access. Compare explicit common-field projections through the existing reconciler and retain conflicting or unmatched occurrences.

The v2 function named `harvest_underlying()` actually requests a selection summary. Its legacy decoder also drops unsupported/negative references, strips aggregation captions and can overwrite duplicate captions. V2 remains intact. Any v3 View Data adapter must verify the actual provider and preserve native/formatted/alias values, duplicate field identities, dictionary references, cap evidence and source bytes. A response's size alone cannot establish that it contains full underlying data.

Tableau's documented readers distinguish summary, underlying and logical-table data and their permissions. They support paged retrieval where single-call methods have limits. See [Tableau's data-access guide](https://help.tableau.com/current/api/embedding_api/en-us/docs/embedding_api_data.html). Our live result is the stronger evidence for this particular workbook; publisher documentation does not grant additional access.

## PDFs: preserve the source and avoid unnecessary rasterization

Prefer the original PDF when available. Extract its native text, table geometry, links, forms and embedded content first, then OCR pages or regions that need it. A screenshot retains rendered appearance and can lose small text, offscreen pages, exact characters and document structure. The [PyMuPDF publisher's extraction guidance](https://artifex.com/blog/text-extraction-strategies-with-pymupdf) supports native extraction followed by selective OCR.

A local six-page born-digital benchmark measured **4,588 bytes for the original PDF versus 1,300,366 bytes for its 200-DPI PNG pages**, about 283 times larger. Native extraction recovered all 240 fixture data rows in about 6.25 ms. This is a controlled example, not a universal compression or speed guarantee; a scanned PDF can behave very differently.

V3 already supports selective page OCR and passes captured download originals into extraction without downloading the same file again. The measured inefficiency is preview generation: the worker currently renders and stores a preview even for a native-text page that needs no OCR. An opt-in `retain_previews: false` implementation has passed focused extraction and actual MCP/CLI checks and is prepared for the a59 candidate. It should skip rasterization when no stage needs pixels and avoid retaining previews when OCR/layout only needs temporary working images. Default serialization and old checkpoints must stay compatible.

A PDF visible in a viewer is not necessarily fully downloaded. [PDF.js documents partial HTTP Range loading](https://github.com/mozilla/pdf.js/wiki/frequently-asked-questions). Future response reuse must distinguish a complete original from partial ranges, bind ranges to one validated resource version, and check coverage before treating the reconstructed file as complete. Capturing a visible page remains useful when only that page is needed or the original cannot be obtained.

## Delivery sequence

1. Keep the verified a58 baseline and its v2 integrity evidence.
2. Add the local Tableau coverage audit and optional suppression of unnecessary PDF previews; verify both against real saved artifacts and focused regression cases.
3. Integrate bounded request-source tracing with exact captured requests and private replay templates, using the successful Montana probe as a regression case.
4. Observe the workbook's actual Data/CSV export interfaces, compare their schemas and grain, and implement a verified decoder for any additional accessible provider.
5. Continue the separate visual-control experiment: fresh pixel/OCR evidence may locate a declared read control, while the resulting request/response remains the source of structured records. OCR itself does not clear access challenges or reveal data that was never delivered.
